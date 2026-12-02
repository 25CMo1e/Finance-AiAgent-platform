"""iFinD MCP Skill 的本机配置读写。

只修改 Skill 自己已有的 ``config/mcp_config.json``（兼容旧版根目录布局）：
找到已存在的 API Key 字段并
原子替换，不猜测/重建第三方配置结构，也不会把 Key 回传给前端。
"""

from __future__ import annotations

import json
import os
import stat
import tempfile
from pathlib import Path
from typing import Any

_CONFIG_NAME = "mcp_config.json"
_KEY_FIELDS = {"api_key", "apikey", "api-key", "ifind_api_key", "auth_token"}
_AUTH_FIELDS = {"authorization"}


def skill_dir() -> Path:
    configured = (os.environ.get("IFIND_MCP_SKILL_DIR") or "").strip()
    if configured:
        return Path(configured).expanduser()
    return Path.home() / ".codex" / "skills" / "ifind-finance-data"


def config_candidates() -> tuple[Path, ...]:
    root = skill_dir()
    # iFinD 1.6.0 将配置放在 config/；同时兼容旧版根目录布局。
    return (root / "config" / _CONFIG_NAME, root / _CONFIG_NAME)


def config_path() -> Path:
    candidates = config_candidates()
    return next((path for path in candidates if path.is_file()), candidates[0])


def _field_kind(name: Any) -> str:
    normalized = str(name).strip().lower()
    if normalized in _KEY_FIELDS:
        return "key"
    if normalized in _AUTH_FIELDS:
        return "authorization"
    return ""


def _find_field(node: Any, kinds: set[str], prefix: tuple[str, ...] = ()):
    if isinstance(node, dict):
        for key, value in node.items():
            kind = _field_kind(key)
            if kind in kinds and isinstance(value, str):
                return prefix + (str(key),), kind
        for key, value in node.items():
            found = _find_field(value, kinds, prefix + (str(key),))
            if found is not None:
                return found
    elif isinstance(node, list):
        for index, value in enumerate(node):
            found = _find_field(value, kinds, prefix + (str(index),))
            if found is not None:
                return found
    return None


def _find_api_key(node: Any):
    # 先找明确的 api_key/apikey 字段；只有不存在时才接受 headers.authorization。
    found = _find_field(node, {"key"})
    if found is not None:
        return found
    return _find_field(node, {"authorization"})


def _get_path(node: Any, path: tuple[str, ...]) -> Any:
    value = node
    for part in path:
        value = value[int(part)] if isinstance(value, list) else value[part]
    return value


def _set_path(node: Any, path: tuple[str, ...], value: Any) -> None:
    parent = _get_path(node, path[:-1]) if len(path) > 1 else node
    key = path[-1]
    if isinstance(parent, list):
        parent[int(key)] = value
    else:
        parent[key] = value


def _load_json(path: Path) -> tuple[dict, str]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise RuntimeError(f"无法读取 {_CONFIG_NAME}：{exc}") from exc
    try:
        payload = json.loads(text)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"{_CONFIG_NAME} 不是合法 JSON：{exc}") from exc
    if not isinstance(payload, dict):
        raise RuntimeError(f"{_CONFIG_NAME} 顶层必须是 JSON 对象")
    return payload, text


def _is_writable(path: Path) -> bool:
    try:
        if path.exists():
            return bool(os.access(path, os.W_OK))
        return path.parent.is_dir() and bool(os.access(path.parent, os.W_OK))
    except OSError:
        return False


def _is_placeholder(value: Any) -> bool:
    normalized = str(value or "").strip().lower()
    markers = (
        "your ifind-mcp key", "your_ifind", "your-ifind",
        "your_api_key", "your-api-key", "your_token", "your-token",
        "placeholder", "replace_me", "replace-me", "请输入", "请填写",
    )
    if any(marker in normalized for marker in markers):
        return True
    return "your" in normalized and ("key" in normalized or "token" in normalized)


def _masked_status(path: Path, payload: dict | None) -> dict:
    if payload is None:
        return {"configured": False, "field": "", "note": ""}
    found = _find_api_key(payload)
    if found is None:
        return {
            "configured": False,
            "field": "",
            "note": f"{_CONFIG_NAME} 中未找到可识别的 API Key 字段",
        }
    field_path, _kind = found
    value = _get_path(payload, field_path)
    stripped = str(value or "").strip()
    configured = bool(stripped) and not _is_placeholder(stripped)
    note = ""
    if not stripped:
        note = "API Key 字段为空"
    elif not configured:
        note = "API Key 仍是占位符"
    return {
        "configured": configured,
        "field": ".".join(field_path),
        "note": note,
    }


def status() -> dict:
    """返回可安全展示的配置状态；响应里永远没有完整 Key。"""

    skill = skill_dir()
    path = config_path()
    skill_exists = skill.is_dir()
    config_exists = path.is_file()
    writable = _is_writable(path)
    payload = None
    error = ""
    if not skill_exists:
        error = f"未找到 iFinD Skill 目录：{skill}"
    elif not config_exists:
        error = f"未找到 {_CONFIG_NAME}：{path}"
    else:
        try:
            payload, _text = _load_json(path)
        except RuntimeError as exc:
            error = str(exc)
    key_state = _masked_status(path, payload)
    return {
        "skill_exists": skill_exists,
        "config_exists": config_exists,
        "config_writable": writable,
        "configured": bool(key_state["configured"] and not error),
        "field": key_state["field"],
        "error": error or key_state["note"],
        "skill_dir": str(skill),
        "config_path": str(path),
    }


def _detect_indent(text: str) -> int | None:
    for line in text.splitlines():
        stripped = line.lstrip(" ")
        if stripped and stripped != line:
            return len(line) - len(stripped)
    return None


def save_api_key(api_key: str) -> dict:
    """原子更新已有配置里的 Key；不创建或猜测第三方配置结构。"""

    value = (api_key or "").strip()
    if not value:
        raise ValueError("请输入 iFinD API Key")
    if len(value) < 8 or len(value) > 4096:
        raise ValueError("iFinD API Key 长度不合理")
    if any(ch in value for ch in "\r\n\x00"):
        raise ValueError("iFinD API Key 含有非法控制字符")

    skill = skill_dir()
    path = config_path()
    if not skill.is_dir():
        raise FileNotFoundError(f"未找到 iFinD Skill 目录：{skill}")
    if not path.is_file():
        raise FileNotFoundError(f"未找到 {_CONFIG_NAME}：{path}")
    if not _is_writable(path):
        raise PermissionError(f"{_CONFIG_NAME} 不可写：{path}")

    payload, original = _load_json(path)
    found = _find_api_key(payload)
    if found is None:
        raise ValueError(
            f"{_CONFIG_NAME} 中未找到可识别的 API Key 字段；"
            "请确认 Skill 配置格式后再试"
        )
    field_path, kind = found

    new_value = f"Bearer {value}" if kind == "authorization" else value
    _set_path(payload, field_path, new_value)

    indent = _detect_indent(original)
    rendered = json.dumps(payload, ensure_ascii=False, indent=indent)
    if original.endswith(("\n", "\r")):
        rendered += "\n"

    tmp_name = ""
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent),
        )
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(rendered)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
        tmp_name = ""
    except OSError as exc:
        raise RuntimeError(f"写入 {_CONFIG_NAME} 失败：{exc}") from exc
    finally:
        if tmp_name:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
    return status()
