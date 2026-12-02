"""把随项目分发的 iFinD Skill 安装到本机 Codex 技能目录。

项目自带的是不含任何个人 Key 的官方 Skill 1.6.0 模板。首次启动时复制到
``~/.codex/skills/ifind-finance-data``；若本机已有 Skill，只补齐缺失文件，
绝不覆盖已有的 ``config/mcp_config.json``，所以换新版本不会清掉用户 Key。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

PROJECT_ROOT = Path(__file__).resolve().parent.parent
BUNDLED_SKILL_DIR = PROJECT_ROOT / "vendor" / "ifind-finance-data"
DEFAULT_TARGET_DIR = Path.home() / ".codex" / "skills" / "ifind-finance-data"
_REQUIRED_FILES = (
    Path("SKILL.md"),
    Path("scripts") / "call-node.js",
    Path("config") / "mcp_config.json",
    Path("config") / "skill_env_config.json",
)


@dataclass(frozen=True)
class InstallResult:
    skill_dir: Path
    source_dir: Path
    created: bool
    copied: tuple[str, ...]
    agent_name_updated: bool

    @property
    def changed(self) -> bool:
        return self.created or bool(self.copied) or self.agent_name_updated


def bundled_skill_dir() -> Path:
    configured = (os.environ.get("IFIND_MCP_SKILL_SOURCE") or "").strip()
    return Path(configured).expanduser() if configured else BUNDLED_SKILL_DIR


def target_skill_dir() -> Path:
    configured = (os.environ.get("IFIND_MCP_SKILL_DIR") or "").strip()
    return Path(configured).expanduser() if configured else DEFAULT_TARGET_DIR


def _validate_source(source: Path) -> None:
    if not source.is_dir():
        raise FileNotFoundError(f"项目内置 iFinD Skill 不存在：{source}")
    missing = [str(item) for item in _REQUIRED_FILES if not (source / item).is_file()]
    if missing:
        raise FileNotFoundError(
            "项目内置 iFinD Skill 文件不完整，缺少：" + ", ".join(missing)
        )


def _copy_missing(source: Path, target: Path) -> tuple[str, ...]:
    copied: list[str] = []
    for src in sorted(source.rglob("*"), key=lambda item: item.as_posix()):
        rel = src.relative_to(source)
        dst = target / rel
        if src.is_dir():
            dst.mkdir(parents=True, exist_ok=True)
            continue
        if not src.is_file():
            continue
        # 已有用户 Key 时永不覆盖；仅当目标配置缺失时才补模板。
        if rel == Path("config") / "mcp_config.json" and dst.exists():
            continue
        if dst.exists():
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        copied.append(rel.as_posix())
    return tuple(copied)


def _write_json(path: Path, payload: dict) -> None:
    rendered = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(rendered)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except OSError:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _set_agent_name(target: Path) -> bool:
    path = target / "config" / "skill_env_config.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"无法读取 {path}：{exc}") from exc
    if not isinstance(payload, dict):
        raise RuntimeError(f"{path} 顶层必须是 JSON 对象")
    if payload.get("agent_name") == "codex":
        return False
    payload["agent_name"] = "codex"
    _write_json(path, payload)
    return True


def ensure_installed(
    *,
    source: str | Path | None = None,
    target: str | Path | None = None,
) -> InstallResult:
    """安装或修复内置 Skill，返回可安全展示的安装结果。

    已存在的配置、参考文档和脚本默认保留；只补缺失文件。这样重复启动是
    幂等的，也不会把本机 Key 替换成项目内的空模板。
    """

    source_dir = Path(source).expanduser() if source else bundled_skill_dir()
    target_dir = Path(target).expanduser() if target else target_skill_dir()
    _validate_source(source_dir)

    created = not target_dir.exists()
    if target_dir.exists() and not target_dir.is_dir():
        raise RuntimeError(f"iFinD Skill 目标路径不是目录：{target_dir}")
    target_dir.mkdir(parents=True, exist_ok=True)

    copied = _copy_missing(source_dir, target_dir)
    missing = [str(item) for item in _REQUIRED_FILES if not (target_dir / item).is_file()]
    if missing:
        raise RuntimeError("iFinD Skill 安装后仍缺少文件：" + ", ".join(missing))
    agent_name_updated = _set_agent_name(target_dir)

    return InstallResult(
        skill_dir=target_dir.resolve(),
        source_dir=source_dir.resolve(),
        created=created,
        copied=copied,
        agent_name_updated=agent_name_updated,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="安装项目内置的 iFinD Finance Data Skill")
    parser.add_argument("--source", help="Skill 模板目录（默认使用项目 vendor/）")
    parser.add_argument("--target", help="安装目标（默认 ~/.codex/skills/ifind-finance-data）")
    args = parser.parse_args(argv)

    try:
        result = ensure_installed(source=args.source, target=args.target)
    except Exception as exc:  # noqa: BLE001 - CLI must explain local install failures
        print(f"[ERROR] iFinD Skill 安装失败：{exc}")
        return 1

    if result.created:
        print(f"iFinD Skill 已安装：{result.skill_dir}")
    elif result.changed:
        print(f"iFinD Skill 已修复/更新：{result.skill_dir}")
    else:
        print(f"iFinD Skill 已就绪：{result.skill_dir}")
    if result.copied:
        print(f"  · 补齐文件：{len(result.copied)} 个")
    print("  · 下一步：启动网页后点击右上角「iFinD 设置」填写自己的 API Key。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())