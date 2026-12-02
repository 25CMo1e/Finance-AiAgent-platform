"""Zero-dependency local web GUI for the financial research Agent.

Run it with::

    python gui.py                     # or: python agent.py --gui
    python -m comps_agent.gui --port 8765

The GUI is a small ``http.server`` app around persistent Agent sessions. Peer
comparison is exposed through Agent Skills, so the browser does not maintain a
second job pipeline for the same workflow.
"""

from __future__ import annotations

import argparse
import base64
import html as html_lib
import json
import os
import re
import socket
import sys
import threading
import time
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, quote, unquote, urlparse

from . import gov as gov_module, mdrender, tools
from .agent_api import agent_chat_payload

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:  # allow "python comps_agent/gui.py" too
    sys.path.insert(0, str(ROOT))

INDEX_PATH = Path(__file__).resolve().parent / "webui" / "index.html"
html_escape = html_lib.escape
DEFAULT_AGENT_SESSIONS_DIR = ROOT / "output" / "agent_sessions"
KB_DIR = ROOT / "kb"                       # 知识库根目录（与代码默认值一致）
KB_MATERIALS_DIR = KB_DIR / "materials"    # 老版单库的材料目录（仅迁移时使用）
KB_PROJECTS_DIR = KB_DIR / "projects"      # 分类知识库：每类一个 index.db + materials/
DESENS_DIR = ROOT / "output" / "desens"    # 文件脱敏页的产出（每次转换一个目录）

# 任务目录里的产出物按类型提供（Office/PDF 走下载，SVG 走内联预览）
_MIME_TYPES = {
    ".svg": "image/svg+xml",
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".md": "text/markdown; charset=utf-8",
    ".csv": "text/csv; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
}

# Refuse oversized submissions early (the body carries the files base64-encoded,
# so the wire size is ~4/3 of the raw bytes).
MAX_BODY_BYTES = 160 * 1024 * 1024

# A client that stalls mid-upload (Wi-Fi switch, laptop going to sleep, dropped
# VPN) must not pin a handler thread forever: give up on the request body after
# this many seconds without receiving *anything*, and reap idle keep-alive
# connections after the longer idle window. Both timeouts are about silence,
# not about total duration, so a slow-but-steady upload is never cut short.
BODY_READ_TIMEOUT = 45.0
IDLE_CONNECTION_TIMEOUT = 75.0

# Bumped whenever the frontend/backend contract changes; shown in the UI so it
# is obvious whether the running process is the current code.
GUI_BUILD = "v22 · 数据治理台账与跨文件核对"


def lan_ips() -> list[str]:
    """Best-effort list of this machine's LAN addresses (for sharing the URL)."""

    ips: list[str] = []
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("8.8.8.8", 80))  # no packets sent; just picks the route
        ips.append(probe.getsockname()[0])
    except OSError:
        pass
    finally:
        probe.close()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip not in ips and not ip.startswith("127."):
                ips.append(ip)
    except OSError:
        pass
    if not ips:
        try:
            ip = socket.gethostbyname(socket.gethostname())
            if ip and not ip.startswith("127."):
                ips.append(ip)
        except OSError:
            pass
    return ips


def check_reachable(host: str, port: int, timeout: float = 2.0) -> bool:
    """Can this machine reach its own LAN address:port? (startup self-check)"""

    if host in ("0.0.0.0", "", "::"):
        return True
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _persist_token(token: str, path: str = ".env") -> bool:
    """Remember an auto-generated access token so restarts keep the same link.

    Without this, every restart mints a new token and every colleague's open
    tab silently starts failing with 401. Returns True when the value was
    written; an existing ``COMPS_GUI_TOKEN`` is never overwritten.
    """

    if not token:
        return False
    env_path = Path(path)
    try:
        existing = env_path.read_text(encoding="utf-8") if env_path.exists() else ""
        if "COMPS_GUI_TOKEN" in existing:
            return False
        prefix = "" if (not existing or existing.endswith("\n")) else "\n"
        with env_path.open("a", encoding="utf-8") as fh:
            fh.write(f"{prefix}\n# 固定访问口令：改掉它，同事手里的旧链接会失效\n"
                     f"COMPS_GUI_TOKEN={token}\n")
        return True
    except OSError:
        return False

def _safe_material_name(name: str) -> str:
    """Strip any directory component so an upload cannot escape the job folder."""

    name = os.path.basename(str(name or "").strip().replace("\\", "/"))
    name = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff._\-()\[\] ]+", "_", name).strip(" .")
    return name or "material"


_KB_MAX_PATH_DEPTH = 24


def _safe_relative_material_path(name: str) -> Path:
    """Turn a browser-supplied relative path into a safe path below materials/.

    Folder imports carry paths like ``集团资料/2024/年报.pdf``.  Keeping those
    directory levels matters: two files with the same basename must not
    overwrite each other.  Absolute prefixes, ``.``/``..`` and empty segments
    are dropped, and every level is sanitised with the same rules as a single
    uploaded filename.
    """

    raw = str(name or "").replace("\\", "/").strip()
    raw = re.sub(r"^[A-Za-z]:", "", raw)
    parts: list[str] = []
    for segment in raw.split("/"):
        if not segment or segment in (".", ".."):
            continue
        safe = _safe_material_name(segment)
        if safe:
            parts.append(safe)
        if len(parts) >= _KB_MAX_PATH_DEPTH:
            break
    return Path(*parts) if parts else Path("material")


def _decode_uploads(items) -> list:
    """Turn ``[{name, data(base64)}]`` from the browser into (name, bytes)."""

    out: list = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "material")
        b64 = item.get("data") or item.get("base64") or ""
        if not b64:
            continue
        try:
            raw = base64.b64decode(str(b64), validate=False)
        except (ValueError, TypeError):
            continue
        if raw:
            out.append((name, raw))
    return out


def _save_kb_upload(name: str, data: bytes, materials_dir: Path) -> Path:
    """把上传文件落到该分类知识库的 materials/，保留文件夹层次。

    同一相对路径再次上传按"更新"处理；不同子目录下的同名文件各自保留。
    """

    root = materials_dir.resolve()
    path = (materials_dir / _safe_relative_material_path(name)).resolve()
    if path != root and root not in path.parents:
        raise OSError("路径越界")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


_TEST_TEXT_CAP = 200_000      # 诊断页回传正文的上限，避免超大文件把响应撑爆


def _clip_text(text: str, cap: int = _TEST_TEXT_CAP) -> str:
    text = text or ""
    if len(text) <= cap:
        return text
    return text[:cap] + f"\n\n…（已截断，全文共 {len(text)} 字符）"


def _ocr_status() -> dict:
    """OCR 测试页要显示的状态：本机配置 + 实测服务健康度。"""

    from . import ocr

    cfg = ocr._config()          # noqa: SLF001 - 与 ocr 模块共用同一份配置读取
    info = ocr.health() if cfg["url"] else {"ok": False, "note": "未配置 COMPS_OCR_URL"}
    return {
        "configured": bool(cfg["url"]),
        "url": cfg["url"],
        "provider": "gateway",
        "model": cfg.get("model", ""),
        "token_set": bool(cfg["token"]),
        "dpi": cfg["dpi"],
        "max_pages": cfg["max_pages"],
        "timeout": cfg["timeout"],
        "allow_public": cfg["allow_public"],
        "cache_dir": str(cfg["cache"]),
        "signature": ocr.signature(),
        "health": info,
    }


def _ocr_test(payload: dict) -> dict:
    """把一份文件走一遍「本地解析 → 内网 OCR」，两边结果并排返回给测试页。

    这是诊断页，不是生产链路：生产链路（``documents.read_document``）只在本地失败时
    才动用 OCR；这里默认也尊重这个判断，只有勾了「强制走 OCR」才会对本地能读的文件
    也发一次请求。
    """

    from . import documents, ocr

    uploads = _decode_uploads(payload.get("files"))
    if not uploads:
        return {"error": "没有收到文件。"}
    name, data = uploads[0]                       # 单文件：诊断页不做批量
    force = bool(payload.get("force"))
    use_cache = bool(payload.get("use_cache", True))

    raw = documents._read_document_raw(name, data)   # noqa: SLF001
    local_ok, reason = documents.local_verdict(raw)
    quality = documents.text_quality(raw.text) if (raw.ok and raw.text) else None

    out: dict = {
        "name": name,
        "bytes": len(data),
        "force": force,
        "use_cache": use_cache,
        "local": {"ok": local_ok, "reason": reason, "kind": raw.kind,
                  "chars": raw.chars, "pages": raw.pages, "note": raw.note,
                  "quality": quality, "text": _clip_text(raw.text)},
        "ocr": None,
    }

    if not ocr.enabled():
        out["ocr"] = {"ok": False, "error": "未配置 COMPS_OCR_URL，OCR 兜底处于关闭状态。"}
        return out
    if not ocr.supports(name, data):
        suffix = Path(name).suffix or "无扩展名"
        out["ocr"] = {"ok": False,
                      "error": f"OCR 服务只处理 PDF 与图片，这个文件被判为「{suffix}」。"}
        return out
    if local_ok and not force:
        out["ocr"] = {"skipped": True,
                      "reason": "本地解析已经通过，真实流程不会把文件送去 OCR。"
                                "想看 OCR 效果请勾选「强制走 OCR」。"}
        return out

    result = ocr.ocr_bytes(name, data, use_cache=use_cache)
    if not result.ok:
        out["ocr"] = {"ok": False, "error": result.error}
        return out
    out["ocr"] = {
        "ok": True,
        "chars": len(result.text),
        "pages": result.pages,
        "engine": result.engine,
        "elapsed": round(result.elapsed, 2),
        "cached": result.cached,
        "quality": documents.text_quality(result.text),
        "text": result.text,
        "html": mdrender.render_ocr(result.text),
    }
    return out


def _kb_info() -> dict:
    """知识库状态 + 可选项（给前端渲染知识库页面用）。"""

    import sys

    from . import embedding, kb
    from .llm import _config, internal_egress_allowed

    overview = kb.overview(KB_DIR)
    vector = overview.get("vector") or {}
    projects = overview.get("projects") or []
    materials_roots = [Path(item["dir"]) / kb.MATERIALS_DIRNAME for item in projects]
    extracted_root = Path(KB_DIR) / kb.EXTRACTED_DIRNAME
    files = []
    for item in overview.get("files", []):
        path = str(item.get("path") or "")
        resolved = str(Path(path).resolve()) if path else ""
        rel_path = Path(path).name
        deletable = False
        for root in materials_roots:
            try:
                rel_path = Path(resolved).relative_to(root.resolve()).as_posix()
                deletable = True
                break
            except (ValueError, OSError):
                continue
        if not deletable:
            try:
                rel_path = "压缩包展开/" + Path(resolved).relative_to(
                    extracted_root.resolve()).as_posix()
            except (ValueError, OSError):
                pass
        files.append({
            "title": item.get("title", ""),
            "name": Path(path).name,
            "rel_path": rel_path,
            "path": path,
            "kind": item.get("kind", ""),
            "project": item.get("project", ""),
            "project_key": item.get("project_key", ""),
            "indexed_at": item.get("indexed_at", ""),
            "note": item.get("note", ""),
            "tables": int(item.get("tables") or 0),
            # 只有落在某个分类 materials/ 里的文件才允许在页面上删除
            "deletable": deletable,
        })
    cfg = _config()
    allowed, why = internal_egress_allowed(cfg["base_url"])
    embed_cfg = embedding.config()
    return {
        "kb_dir": str(KB_DIR),
        "projects_dir": str(KB_PROJECTS_DIR),
        "documents": overview.get("documents", 0),
        "chunks": overview.get("chunks", 0),
        "tables": overview.get("tables", 0),
        "table_rows": overview.get("table_rows", 0),
        "by_kind": overview.get("by_kind", {}),
        "files": files,
        "vector": {
            "enabled": vector.get("enabled"),
            "ready": vector.get("ready"),
            "coverage": vector.get("coverage"),
            "vectors": vector.get("vectors"),
            "chunks": vector.get("chunks"),
            "pending": vector.get("pending"),
            "model": vector.get("model"),
            "dim": vector.get("dim"),
            "reason": vector.get("reason", ""),
            "last_error": vector.get("last_error", ""),
        },
        "projects": projects,
        "embedding": {
            "provider": "gateway",
            "model": embed_cfg.model,
            "base_url": embed_cfg.base_url,
            "batch_size": embed_cfg.batch_size,
            "python": sys.version.split()[0],
            "executable": sys.executable,
        },
        "llm": {
            "available": bool(cfg["api_key"]),
            "model": cfg["model"],
            "kb_model": cfg["kb_model"],
            "base_url": cfg["base_url"],
            "internal_egress_allowed": allowed,
            "internal_egress_reason": why,
            "block_switch": os.environ.get("KB_BLOCK_INTERNAL_EGRESS", "0"),
        },
        "build": GUI_BUILD,
    }


def _kb_table_catalog(scope: str = "") -> dict:
    """Read the local structured-table catalog; never parses source files."""

    from . import kb

    return kb.structured_table_catalog(KB_DIR, scope=scope)


def _kb_table_preview(project: str, table_id: int, *,
                      limit: int = 40, offset: int = 0) -> dict:
    """Read a bounded table page from the local index."""

    from . import kb

    project = (project or "").strip()
    if not project:
        raise ValueError("请选择一个知识库分类")
    if int(table_id) <= 0:
        raise ValueError("表编号无效")
    return kb.structured_table_preview(
        KB_DIR, project=project, table_id=int(table_id),
        limit=max(1, min(int(limit), 200)), offset=max(0, int(offset)))


def _kb_upload(payload: dict) -> dict:
    """上传文件 → 落盘 → 走工具注册表入库（同一路径有审计、有 caller）。"""

    from . import kb

    uploads = _decode_uploads(payload.get("files"))
    if not uploads:
        return {"error": "没有收到文件。"}
    category = (str(payload.get("category") or "").strip()
                or str(payload.get("project") or "").strip()
                or kb.UNCATEGORIZED)
    project_dir = kb.ensure_project(KB_DIR, category)
    materials = project_dir / kb.MATERIALS_DIRNAME
    saved: list[str] = []
    failed: list[dict] = []
    for name, data in uploads:
        try:
            saved.append(str(_save_kb_upload(name, data, materials)))
        except OSError as exc:
            failed.append({"name": name, "error": f"保存失败：{exc}"})
    outcome = {"saved": saved, "failed": failed}
    outcome["category"] = kb.project_name(project_dir)
    if saved:
        result = tools.call("kb_index", paths=saved, kb_dir=str(project_dir))
        outcome["ok"] = bool(result.get("ok"))
        outcome["stats"] = result.get("result") if result.get("ok") else None
        if not result.get("ok"):
            outcome["error"] = result.get("error")
    outcome["status"] = _kb_info()
    return outcome


def _kb_delete(payload: dict) -> dict:
    """删除某个分类里网页上传的文件，并同步清理该分类自己的索引。"""

    import glob as _glob

    from . import kb

    requested = _safe_relative_material_path(str(payload.get("name") or ""))
    category = str(payload.get("category") or "").strip()
    projects = kb.list_projects(KB_DIR)
    if category:
        projects = [item for item in projects
                    if item["name"] == category or item["key"] == category]
    # 没传分类时：在所有分类里找同名文件（兼容旧前端）
    for item in projects:
        materials = Path(item["dir"]) / kb.MATERIALS_DIRNAME
        target = (materials / requested).resolve()
        if not target.is_file() and len(requested.parts) == 1:
            # 兼容旧前端：只传文件名时，到子目录里找唯一的同名文件。
            pattern = _glob.escape(requested.name) + ".*"
            matches = sorted(p for p in materials.rglob(pattern) if p.is_file())
            if len(matches) == 1:
                target = matches[0].resolve()
        if not target.is_file():
            continue
        try:
            relative = target.relative_to(materials.resolve())
        except ValueError:
            return {"error": "路径越界。"}
        target.unlink()
        result = tools.call("kb_index", paths=[str(materials)], kb_dir=item["dir"])
        return {"ok": bool(result.get("ok")), "removed": relative.as_posix(),
                "category": item["name"],
                "error": result.get("error"), "status": _kb_info()}
    return {"error": f"文件不存在：{requested.as_posix()}"}


def _kb_export_result(payload: dict) -> dict:
    """导出问答结果为 Word / Markdown / 对比 CSV。"""

    from . import kb_export

    result = payload.get("result")
    if not isinstance(result, dict):
        raise ValueError("缺少要导出的回答内容。")
    return kb_export.export_answer(result, str(payload.get("format") or "docx"))


def _kb_archive_result(payload: dict) -> dict:
    """把同一份 Word 报告直接写入知识库并更新索引。"""

    from . import kb_export

    result = payload.get("result")
    if not isinstance(result, dict):
        raise ValueError("缺少要入库的回答内容。")
    result_scope = str(result.get("scope") or "").strip()
    category = (str(payload.get("category") or "").strip()
                or result_scope
                or "未分类")
    if category == "全部":
        category = "未分类"
    return kb_export.archive_answer(result, category, kb_root=KB_DIR)


# ---- 文件脱敏：OCR / 版式还原 → 可编辑 Word --------------------------------

_DESENS_ID = re.compile(r"\d{8}-\d{6}-[0-9a-f]{6}")


def _desens_convert(payload: dict) -> dict:
    """把上传的文件转成可编辑 Word（可选脱敏），返回预览与下载信息。"""

    from . import desens

    uploads = _decode_uploads(payload.get("files"))
    if not uploads:
        return {"error": "没有收到文件。"}
    name, data = uploads[0]           # 一次一份：多份会分不清哪个 docx 对应哪份原稿
    selected = [str(rule) for rule in (payload.get("rules") or [])
                if isinstance(rule, (str, int))]
    keywords = [w.strip() for w in
                re.split(r"[,，;；\n\r\t]+", str(payload.get("keywords") or ""))
                if w.strip()][:50]
    job_id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
    out_dir = DESENS_DIR / job_id
    try:
        result = desens.convert(
            name, data, out_dir,
            mode="absolute" if str(payload.get("mode")) == "absolute" else "flow",
            rule_ids=selected, keywords=keywords,
            style="partial" if str(payload.get("style")) == "partial" else "token",
            mark_masks=bool(payload.get("mark_masks")),
            force_ocr=bool(payload.get("force_ocr")),
            use_cache=bool(payload.get("use_cache", True)),
            max_pages=int(payload.get("max_pages") or 50),
        )
    except desens.DesensError as exc:
        return {"error": str(exc)}
    except Exception as exc:          # noqa: BLE001 - 页面要看到原因，而不是空白 500
        return {"error": f"转换失败：{type(exc).__name__}: {exc}"}
    result["id"] = job_id
    result["docx"]["url"] = (f"/api/desens/files/{job_id}/"
                             f"{quote(result['docx']['name'])}")
    return result


def _kb_request(payload: dict) -> tuple[dict, Optional[str]]:
    """校验并转换 /api/kb/ask{,/stream} 的请求参数。"""

    from . import kb_qa

    question = str(payload.get("question") or "").strip()
    if not question:
        return {}, "请输入问题。"
    top_k = payload.get("top_k") or kb_qa.DEFAULT_TOP_K
    try:
        top_k = max(1, min(10, int(top_k)))
    except (TypeError, ValueError):
        top_k = kb_qa.DEFAULT_TOP_K
    retrieval = str(payload.get("retrieval") or "auto").strip().lower() or "auto"
    if retrieval not in ("auto", "hybrid", "bm25", "vector"):
        retrieval = "auto"
    return {
        "question": question,
        "kb_dir": KB_DIR,
        "top_k": top_k,
        "scope": str(payload.get("scope") or "").strip(),
        "retrieval": retrieval,
        "use_llm": bool(payload.get("use_llm", True)),
    }, None


def _kb_ask(payload: dict) -> dict:
    from . import kb_qa

    kwargs, error = _kb_request(payload)
    if error:
        return {"error": error}
    return kb_qa.ask(**kwargs)


def _gov_scan(payload: dict) -> dict:
    """上传文件 → 文件台账、事实表和跨文件差异；整个过程只读源文件。"""

    try:
        files = _decode_uploads(payload.get("files"))
        if not files:
            return {"error": "请至少上传一个文件。"}
        options = payload.get("options") or {}
        if not isinstance(options, dict):
            return {"error": "options 必须是对象。"}
        return gov_module.scan(files, options=options)
    except Exception as exc:  # noqa: BLE001 - 页面需要看到可操作的原因
        return {"error": f"{type(exc).__name__}: {exc}"}


def _gov_feedback(payload: dict) -> dict:
    return gov_module.save_review(
        str(payload.get("conflict_id") or ""),
        str(payload.get("action") or ""),
        chosen=str(payload.get("chosen") or ""),
        note=str(payload.get("note") or ""),
    )


class Handler(BaseHTTPRequestHandler):
    server_version = "CompsGui/1.0"
    protocol_version = "HTTP/1.1"
    # Applied by StreamRequestHandler.setup(): an idle keep-alive connection is
    # closed instead of blocking a thread until the client comes back.
    timeout = IDLE_CONNECTION_TIMEOUT
    agent_service: object
    token: str = ""  # shared access token; empty = open access

    # -- sessions / access control ---------------------------------------
    def _prepare(self) -> None:
        """Resolve the browser session and check the (optional) access token."""

        jar = SimpleCookie()
        try:
            jar.load(self.headers.get("Cookie") or "")
        except Exception:  # noqa: BLE001
            jar = SimpleCookie()
        self.cookies = {k: v.value for k, v in jar.items()}
        self.new_cookies: dict[str, str] = {}

        sid = self.cookies.get("comps_sid", "")
        if not re.fullmatch(r"[0-9a-f]{16,32}", sid or ""):
            sid = uuid.uuid4().hex
            self.new_cookies["comps_sid"] = sid
        self.sid = sid

        params = parse_qs(urlparse(self.path).query)
        supplied = (
            (params.get("token") or [""])[0]
            or self.headers.get("X-Auth-Token")
            or self.cookies.get("comps_token", "")
        )
        self.authed = (not self.token) or (supplied == self.token)
        if self.token and self.authed and self.cookies.get("comps_token") != self.token:
            self.new_cookies["comps_token"] = self.token

    def _client_is_local(self) -> bool:
        return (self.client_address[0] or "") in ("127.0.0.1", "::1")

    def _login_page(self, error: str = "") -> None:
        tip = f'<p class="err">{html_escape(error)}</p>' if error else ""
        body = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>AI 平台 Demo · 访问口令</title>
<style>
 body{{font:14px -apple-system,BlinkMacSystemFont,"PingFang SC",sans-serif;background:#f5f6f8;color:#16181d;
      display:grid;place-items:center;height:100vh;margin:0}}
 form{{background:#fff;border:1px solid #e3e6ea;border-radius:12px;padding:28px 30px;width:min(92vw,360px);
      box-shadow:0 8px 24px -12px rgba(16,24,40,.18)}}
 h1{{font-size:16px;margin:0 0 6px}} p{{margin:0 0 16px;color:#6b7280;font-size:12.5px;line-height:1.6}}
 input{{width:100%;box-sizing:border-box;padding:10px 12px;font:inherit;border:1px solid #e3e6ea;border-radius:9px}}
 input:focus{{outline:none;border-color:#2f4fd8;box-shadow:0 0 0 3px #eef1fe}}
 button{{width:100%;margin-top:12px;padding:10px;border:0;border-radius:9px;background:#2f4fd8;color:#fff;
        font:inherit;font-weight:600;cursor:pointer}}
 .err{{color:#b91c1c;font-size:12.5px}}
</style></head>
<body><form method="post" action="/login">
 <h1>AI 平台 Demo</h1>
 <p>请输入访问口令（由分享链接的同事提供）。</p>{tip}
 <input name="token" type="password" placeholder="访问口令" autofocus autocomplete="current-password">
 <button type="submit">进入</button>
</form></body></html>"""
        self._text(body, "text/html; charset=utf-8", code=401)

    def log_message(self, fmt: str, *args) -> None:
        line = fmt % args
        if any(code in line for code in ('" 200 ', '" 202 ', '" 204 ')):
            return  # keep the console quiet for routine traffic
        sys.stderr.write("  · %s\n" % line)

    def log_error(self, fmt: str, *args) -> None:
        line = fmt % args
        if "timed out" in line:
            return  # routine: an idle keep-alive client simply went away
        sys.stderr.write("  · %s\n" % line)

    def _send(self, code: int, body: bytes, ctype: str, extra: Optional[dict] = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for name, value in getattr(self, "new_cookies", {}).items():
            self.send_header("Set-Cookie", f"{name}={value}; Path=/; HttpOnly; SameSite=Lax")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, payload, code: int = 200, extra: Optional[dict] = None) -> None:
        self._send(code, json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8", extra)

    # -- SSE：知识库问答流式输出 -----------------------------------------
    def _sse_open(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Transfer-Encoding", "chunked")
        for name, value in getattr(self, "new_cookies", {}).items():
            self.send_header("Set-Cookie", f"{name}={value}; Path=/; HttpOnly; SameSite=Lax")
        self.end_headers()
        self._sse_closed = False

    def _sse_send(self, event: str, data: dict) -> None:
        if getattr(self, "_sse_closed", False):
            return
        raw = (
            f"event: {event}\n"
            f"data: {json.dumps(data, ensure_ascii=False)}\n\n"
        ).encode("utf-8")
        chunk = f"{len(raw):X}\r\n".encode("ascii") + raw + b"\r\n"
        try:
            self.wfile.write(chunk)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self._sse_closed = True

    def _sse_finish(self) -> None:
        if getattr(self, "_sse_closed", False):
            return
        try:
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self._sse_closed = True

    def _kb_ask_stream(self, payload: dict) -> None:
        from . import kb_qa

        kwargs, error = _kb_request(payload)
        if error:
            self._error(400, error)
            return
        self._sse_open()
        self._sse_send("status", {"stage": "retrieval",
                                  "message": "正在检索知识库并规划对比…"})

        def on_stage(stage: str, data: dict) -> None:
            message = "正在生成回答…" if stage == "generating" else stage
            self._sse_send("status", {"stage": stage, "message": message, **data})

        def on_delta(text: str) -> None:
            self._sse_send("delta", {"text": text})

        try:
            result = kb_qa.ask(**kwargs, on_delta=on_delta, on_stage=on_stage)
        except Exception as exc:  # noqa: BLE001 - 流已开始，错误只能作为事件返回
            self._sse_send("error", {"error": f"{type(exc).__name__}: {exc}"})
            self._sse_finish()
            return
        self._sse_send("done", result)
        self._sse_finish()

    def _error(self, code: int, message: str, extra: Optional[dict] = None) -> None:
        self._json({"error": message}, code=code, extra=extra)

    def _read_body(self, length: int) -> Optional[bytes]:
        """Read the whole request body, but never block on a stalled client.

        Returns ``None`` after answering the client itself (408 on silence,
        400 when the connection died mid-body); the caller must then bail out.
        Chunked reads mean the timeout only fires when *no* bytes arrive, so a
        slow-but-steady upload is not cut short.
        """

        if length <= 0:
            return b"{}"
        chunks: list[bytes] = []
        remaining = length
        try:
            self.connection.settimeout(BODY_READ_TIMEOUT)
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, 1 << 20))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
        except OSError as exc:  # socket.timeout / ConnectionResetError / ...
            self.close_connection = True
            self._error(
                408,
                f"上传中断：等待请求体超过 {int(BODY_READ_TIMEOUT)} 秒没有收到数据"
                f"（{type(exc).__name__}）。请重试；材料较大时建议压缩或拆分后再提交。",
                extra={"Connection": "close"},
            )
            return None
        finally:
            try:
                self.connection.settimeout(self.timeout or None)
            except OSError:
                pass
        if remaining > 0:
            self.close_connection = True
            self._error(
                400,
                f"上传未完成：连接在收到 {length - remaining}/{length} 字节时断开。请重试。",
                extra={"Connection": "close"},
            )
            return None
        return b"".join(chunks)

    def _drain_body(self, budget: int = 16 * 1024 * 1024,
                    deadline: float = 3.0) -> None:
        """Discard (part of) an unread body so the client can still read our reply.

        Used on the 413 path: closing a socket that still has incoming data
        makes the OS send RST, which can destroy the response the browser is
        about to parse. Bounded both in bytes and in time.
        """

        if not self.close_connection:
            return
        end = time.monotonic() + deadline
        remaining = budget
        try:
            self.connection.settimeout(0.5)
            while remaining > 0 and time.monotonic() < end:
                chunk = self.rfile.read(min(remaining, 1 << 20))
                if not chunk:
                    break
                remaining -= len(chunk)
        except OSError:
            pass

    def _text(self, text: str, ctype: str = "text/plain; charset=utf-8",
              code: int = 200, extra: Optional[dict] = None) -> None:
        self._send(code, text.encode("utf-8"), ctype, extra)

    def _agent_error(self, exc: Exception) -> None:
        if isinstance(exc, FileNotFoundError):
            self._error(404, str(exc))
        elif isinstance(exc, PermissionError):
            self._error(403, str(exc))
        elif isinstance(exc, ValueError):
            self._error(400, str(exc))
        else:
            self._error(500, f"{type(exc).__name__}: {exc}")

    def do_GET(self) -> None:  # noqa: N802
        self._prepare()
        if not self.authed:
            self._login_page()
            return
        parsed_url = urlparse(self.path)
        path = unquote(parsed_url.path)
        query = parse_qs(parsed_url.query)

        if path in ("/", "/index.html"):
            if not INDEX_PATH.exists():
                self._error(500, "缺少前端文件 comps_agent/webui/index.html")
                return
            self._text(INDEX_PATH.read_text(encoding="utf-8"), "text/html; charset=utf-8")
            return

        if path == "/favicon.ico":
            self._send(204, b"", "image/x-icon")
            return

        if path == "/api/config":
            from .llm import _config

            cfg = _config()
            sessions = self.agent_service.sessions.root
            label = (
                str(sessions.relative_to(ROOT))
                if str(sessions).startswith(str(ROOT))
                else str(sessions)
            )
            self._json({
                "llm_available": bool(cfg["api_key"]),
                "llm_model": cfg["model"],
                "runs_dir": str(sessions),
                "runs_label": label,
                "python": sys.version.split()[0],
                "build": GUI_BUILD,
                "is_local": self._client_is_local(),
                "token_required": bool(self.token),
                "tools": [{"name": t.name, "title": t.title, "scopes": list(t.scopes),
                           "read_only": t.read_only}
                          for t in _platform_tools()],
            })
            return

        if path == "/api/tools":
            self._json([t.schema() for t in _platform_tools()])
            return

        agent_parts = [p for p in path.split("/") if p]
        if len(agent_parts) == 4 and agent_parts[:3] == ["api", "agent", "sessions"]:
            try:
                self._json(self.agent_service.get_session(agent_parts[3], self.sid))
            except Exception as exc:  # noqa: BLE001 - mapped to HTTP status
                self._agent_error(exc)
            return
        if len(agent_parts) == 4 and agent_parts[:3] == ["api", "agent", "jobs"]:
            try:
                job = self.agent_service.get_job(agent_parts[3], self.sid)
                self._json(job.snapshot())
            except Exception as exc:  # noqa: BLE001
                self._agent_error(exc)
            return
        if (
            len(agent_parts) >= 6
            and agent_parts[:3] == ["api", "agent", "sessions"]
            and agent_parts[4] == "files"
        ):
            try:
                session = self.agent_service.sessions.load(
                    agent_parts[3], owner=self.sid
                )
                base = session.directory.resolve()
                target = (base / Path(*agent_parts[5:])).resolve()
                target.relative_to(base)
                if not target.is_file():
                    raise FileNotFoundError("artifact not found")
                ctype = _MIME_TYPES.get(
                    target.suffix.lower(), "application/octet-stream"
                )
                force_download = (
                    (query.get("download") or [""])[0].lower()
                    in ("1", "true", "yes")
                )
                extra = None
                if force_download or target.suffix.lower() in (".docx", ".pdf"):
                    ascii_name = re.sub(
                        r"[^0-9A-Za-z._-]+", "_", target.name
                    ) or "artifact"
                    extra = {
                        "Content-Disposition": (
                            f'attachment; filename="{ascii_name}"; '
                            f"filename*=UTF-8''{quote(target.name)}"
                        )
                    }
                self._send(200, target.read_bytes(), ctype, extra)
            except Exception as exc:  # noqa: BLE001
                self._agent_error(exc)
            return
        if (
            len(agent_parts) >= 6
            and agent_parts[:3] == ["api", "agent", "sessions"]
            and agent_parts[4] == "render"
        ):
            try:
                html = self.agent_service.render_artifact(
                    agent_parts[3], str(Path(*agent_parts[5:])), owner=self.sid
                )
                self._text(html, "text/html; charset=utf-8")
            except Exception as exc:  # noqa: BLE001
                self._agent_error(exc)
            return

        if path == "/api/kb/status":
            self._json(_kb_info())
            return

        if path == "/api/kb/tables":
            try:
                self._json(_kb_table_catalog(
                    (query.get("scope") or [""])[0]))
            except Exception as exc:  # noqa: BLE001 - 预览错误要回显原因
                self._agent_error(exc)
            return

        if path == "/api/kb/table":
            try:
                table_id = int((query.get("id") or query.get("table_id") or ["0"])[0])
                limit = int((query.get("limit") or ["40"])[0])
                offset = int((query.get("offset") or ["0"])[0])
                self._json(_kb_table_preview(
                    (query.get("project") or [""])[0], table_id,
                    limit=limit, offset=offset))
            except Exception as exc:  # noqa: BLE001 - 预览错误要回显原因
                self._agent_error(exc)
            return

        if path == "/api/settings/ifind":
            if not self._client_is_local():
                self._error(403, "仅本机可管理 iFinD API Key。")
                return
            from . import ifind_settings

            try:
                self._json(ifind_settings.status())
            except Exception as exc:  # noqa: BLE001
                self._agent_error(exc)
            return

        if path == "/api/ocr/status":
            self._json(_ocr_status())
            return

        if path == "/api/desens/options":
            from . import desens

            self._json(desens.options())
            return

        parts = [p for p in path.split("/") if p]
        # 文件脱敏页下载：/api/desens/files/<job_id>/<文件名>
        if len(parts) == 5 and parts[:3] == ["api", "desens", "files"]:
            job_id, fname = parts[3], parts[4]
            if not _DESENS_ID.fullmatch(job_id):
                self._error(400, "任务号不合法。")
                return
            base = (DESENS_DIR / job_id).resolve()
            target = (base / fname).resolve()
            try:
                target.relative_to(base)
            except ValueError:
                self._error(403, "路径越界。")
                return
            if not target.is_file():
                self._error(404, "文件不存在或已被清理。")
                return
            ascii_name = re.sub(r"[^0-9A-Za-z._-]+", "_", target.name) or "document.docx"
            self._send(200, target.read_bytes(),
                       _MIME_TYPES.get(target.suffix.lower(),
                                       "application/octet-stream"),
                       {"Content-Disposition": f'attachment; filename="{ascii_name}"; '
                                               f"filename*=UTF-8''{quote(target.name)}"})
            return
        self._error(404, "未找到路由。")

    def do_HEAD(self) -> None:  # noqa: N802
        self.do_GET()

    def do_POST(self) -> None:  # noqa: N802
        self._prepare()
        path = unquote(urlparse(self.path).path)
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY_BYTES:
            # Answer before reading: the body carries files base64-encoded, so
            # the wire size is ~4/3 of the raw bytes. Explicitly end the
            # connection, otherwise the unread body desyncs the keep-alive
            # stream and the browser never sees this message.
            self._error(
                413,
                f"提交内容过大：请求体 {length / 1048576:.1f}MB，超过 "
                f"{MAX_BODY_BYTES // 1048576}MB 上限（文件经 base64 会膨胀约 1/3，"
                "原始材料请控制在 120MB 以内）。请压缩或拆分后再提交。",
                extra={"Connection": "close"},
            )
            self._drain_body()
            return
        raw = self._read_body(length)
        if raw is None:  # already answered: timeout (408) or truncated upload (400)
            return

        if path == "/login":
            form = parse_qs(raw.decode("utf-8", "ignore"))
            supplied = (form.get("token") or [""])[0]
            if self.token and supplied == self.token:
                self.new_cookies["comps_token"] = self.token
                self._send(303, b"", "text/plain; charset=utf-8",
                           {"Location": "/"})
            else:
                self._login_page("口令不对，请向分享链接的同事确认。")
            return

        if not self.authed:
            self._error(401, "需要访问口令。")
            return

        try:
            payload = json.loads(raw.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._error(400, "请求体不是合法 JSON。")
            return

        if path == "/api/settings/ifind":
            if not self._client_is_local():
                self._error(403, "仅本机可管理 iFinD API Key。")
                return
            from . import ifind_settings

            try:
                if not isinstance(payload, dict):
                    raise ValueError("请求体必须是 JSON 对象")
                status = ifind_settings.save_api_key(str(payload.get("api_key") or ""))
                self._json({"saved": True, "status": status})
            except Exception as exc:  # noqa: BLE001
                self._agent_error(exc)
            return

        if path == "/api/agent/sessions":
            try:
                session = self.agent_service.create_session(self.sid)
                self._json(
                    {
                        "session_id": session.id,
                        "session": self.agent_service.get_session(
                            session.id, self.sid
                        ),
                    },
                    code=201,
                )
            except Exception as exc:  # noqa: BLE001
                self._agent_error(exc)
            return

        if path == "/api/agent/chat":
            try:
                request = agent_chat_payload(payload)
                uploads = _decode_uploads(payload.get("files"))
                job = self.agent_service.start_chat(
                    request["session_id"],
                    request["message"],
                    owner=self.sid,
                    uploads=uploads,
                )
                self._json({"job_id": job.id}, code=202)
            except Exception as exc:  # noqa: BLE001
                self._agent_error(exc)
            return

        # ---- OCR 测试页：本地解析 vs 内网 OCR 对照 -------------------------
        if path == "/api/ocr/test":
            result = _ocr_test(payload)
            if result.get("error"):
                self._error(400, str(result["error"]))
                return
            self._json(result)
            return

        # ---- 文件脱敏页：OCR / 版式还原 → 可编辑 Word -----------------------
        if path == "/api/desens/convert":
            result = _desens_convert(payload)
            if result.get("error"):
                self._error(400, str(result["error"]))
                return
            self._json(result)
            return

        # ---- 数据治理：文件台账 / 跨文件差异 / 人工确认 ---------------------
        if path == "/api/gov/scan":
            result = _gov_scan(payload)
            if result.get("error"):
                self._error(400, str(result["error"]))
                return
            self._json(result)
            return

        if path == "/api/gov/feedback":
            result = _gov_feedback(payload)
            if result.get("error"):
                self._error(400, str(result["error"]))
                return
            self._json(result)
            return

        # ---- 知识库：上传入库 / 删除 / 问答 / 重建向量 ----------------------
        if path == "/api/kb/upload":
            result = _kb_upload(payload)
            if result.get("error") and not result.get("saved"):
                self._error(400, str(result["error"]))
                return
            if result.get("failed") and not result.get("saved"):
                self._error(400, "；".join(item["error"] for item in result["failed"]))
                return
            self._json(result)
            return

        if path == "/api/kb/delete":
            result = _kb_delete(payload)
            if result.get("error") and not result.get("ok"):
                self._error(400, str(result["error"]))
                return
            self._json(result)
            return

        if path == "/api/kb/ask":
            result = _kb_ask(payload)
            if result.get("error"):
                self._error(400, str(result["error"]))
                return
            self._json(result)
            return

        if path == "/api/kb/ask/stream":
            self._kb_ask_stream(payload)
            return

        if path == "/api/kb/export":
            try:
                exported = _kb_export_result(payload)
            except ValueError as exc:
                self._error(400, str(exc))
                return
            except Exception as exc:  # noqa: BLE001 - 导出失败要回显原因
                self._error(500, f"{type(exc).__name__}: {exc}")
                return
            name = exported["filename"]
            ascii_name = re.sub(r"[^0-9A-Za-z._-]+", "_", name) or "answer"
            self._send(
                200, exported["body"], exported["content_type"],
                {"Content-Disposition": (
                    f'attachment; filename="{ascii_name}"; '
                    f"filename*=UTF-8''{quote(name)}"
                )},
            )
            return

        if path == "/api/kb/archive":
            try:
                archived = _kb_archive_result(payload)
            except ValueError as exc:
                self._error(400, str(exc))
                return
            except Exception as exc:  # noqa: BLE001 - 入库失败要回显原因
                self._error(500, f"{type(exc).__name__}: {exc}")
                return
            self._json({**archived, "status": _kb_info()})
            return

        if path == "/api/kb/rebuild-vectors":
            outcome = tools.call("kb_vector", action="rebuild",
                                 force=bool(payload.get("force")), kb_dir=str(KB_DIR))
            if not outcome.get("ok"):
                self._error(500, str(outcome.get("error") or "重建失败"))
                return
            self._json({"ok": True, "result": outcome.get("result"),
                        "status": _kb_info()})
            return

        self._error(404, "未找到路由。")


def _platform_tools():
    """Registered platform capabilities (empty if the registry is unavailable)."""

    try:
        from . import tools as tool_registry

        return tool_registry.all_tools()
    except Exception:  # noqa: BLE001 - 能力清单缺失不应影响服务启动
        return []


def build_server(host: str = "127.0.0.1", port: int = 8765,
                 session_root: Path = DEFAULT_AGENT_SESSIONS_DIR,
                 token: str = "", agent_service=None) -> ThreadingHTTPServer:
    if agent_service is None:
        from .agent_api import AgentApiService

        agent_service = AgentApiService(session_root)
    handler = type(
        "BoundHandler",
        (Handler,),
        {"token": token, "agent_service": agent_service},
    )
    httpd = _QuietThreadingHTTPServer((host, port), handler)
    httpd.daemon_threads = True
    return httpd


class _QuietThreadingHTTPServer(ThreadingHTTPServer):
    """Threaded HTTP server that stays quiet when a client simply walks away.

    Closing a laptop lid or switching Wi-Fi leaves keep-alive sockets reset
    (or half-open); that is routine here, not an error worth a traceback in the
    console the user is watching.
    """

    def handle_error(self, request, client_address) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


def main(argv: Optional[list[str]] = None) -> int:
    from .llm import _load_dotenv

    _load_dotenv()  # so COMPS_GUI_TOKEN / DEEPSEEK_* can live in .env
    parser = argparse.ArgumentParser(description="Web GUI for the financial research Agent")
    parser.add_argument("--host", default="127.0.0.1", help="bind host (default 127.0.0.1)")
    parser.add_argument("--lan", action="store_true",
                        help="bind 0.0.0.0 so colleagues on the office network can open it")
    parser.add_argument("--port", type=int, default=8765, help="bind port (default 8765; 0 = random free port)")
    parser.add_argument(
        "--out",
        default=str(DEFAULT_AGENT_SESSIONS_DIR),
        help="directory for persisted Agent sessions",
    )
    parser.add_argument("--token", default=os.environ.get("COMPS_GUI_TOKEN", ""),
                        help="shared access token; also read from $COMPS_GUI_TOKEN")
    parser.add_argument("--no-auth", action="store_true",
                        help="do not require a token (only for a trusted network)")
    parser.add_argument("--no-browser", action="store_true", help="do not open a browser window")
    args = parser.parse_args(argv)
    if args.no_auth:
        # --no-auth 必须覆盖 .env 里的 COMPS_GUI_TOKEN，否则本机联调仍会跳登录页。
        args.token = ""

    # 项目内置官方 Skill 模板；第一次启动自动安装，已有 Key 不会被覆盖。
    try:
        from .ifind_installer import ensure_installed

        install = ensure_installed()
        if install.created:
            print(f"  · 已自动安装 iFinD Skill：{install.skill_dir}")
        elif install.changed:
            print(f"  · 已补齐 iFinD Skill：{install.skill_dir}")
        else:
            print(f"  · iFinD Skill 已就绪：{install.skill_dir}")
    except Exception as exc:  # noqa: BLE001 - Skill 安装失败不应阻止其他页面启动
        print(f"  · ⚠ iFinD Skill 自动安装失败：{type(exc).__name__}: {exc}")

    # Secure by default when sharing: generate a token if the user did not
    # provide one, and print it as part of the share link.
    auto_token = False
    if args.lan and not args.token and not args.no_auth:
        args.token = "comps-" + uuid.uuid4().hex[:6]
        auto_token = True
    pinned = _persist_token(args.token) if auto_token else False

    # 老版本只有一个 kb/index.db；启动时按 project 拆成分类知识库（幂等，失败不影响启动）
    try:
        from . import kb

        outcome = kb.migrate_legacy(KB_DIR, log=print)
        if outcome.get("migrated"):
            print(f"  · 已把旧库拆分为 {len(outcome.get('projects') or [])} 个分类知识库"
                  f"（旧库备份：{Path(outcome.get('backup', '')).name}）")
    except Exception as exc:  # noqa: BLE001 - 迁移失败也要能起服务
        print(f"  · ⚠ 旧知识库迁移失败：{type(exc).__name__}: {exc}")

    host = "0.0.0.0" if args.lan else args.host
    httpd = build_server(host, args.port, Path(args.out), token=args.token)
    host, port = httpd.server_address[0], httpd.server_address[1]
    url = f"http://{host}:{port}/"

    print("AI 平台 Demo 已启动（场景：金融研究 Agent）")
    print(f"  · 本机地址：http://127.0.0.1:{port}/")
    if args.lan or host == "0.0.0.0":
        ips = lan_ips()
        for ip in ips:
            suffix = f"?token={args.token}" if args.token else ""
            print(f"  · 同事访问：http://{ip}:{port}/{suffix}")
        if ips:
            ok = check_reachable(ips[0], port)
            print(f"  · 自检：局域网地址{'可达 ✓' if ok else '连不通 ✗'}"
                  + ("" if ok else "（多为防火墙未放行，见下方提示）"))
        if auto_token and pinned:
            print(f"  · 访问口令（自动生成，已写入 .env，以后重启不变）：{args.token}")
        elif auto_token:
            print(f"  · 访问口令（自动生成，本次有效）：{args.token}")
            print("     想每次一样就写进 .env：COMPS_GUI_TOKEN=你的口令；"
                  "完全不要口令用 --no-auth")
        if not args.token:
            print("  ⚠️ 未设置访问口令：局域网内任何人都能打开并发起任务（会消耗你的 API key）。")
            print("     建议加：--token <口令>，或写入 .env 的 COMPS_GUI_TOKEN")
    else:
        print(f"  · 地址：{url}")
    print(f"  · Agent 会话目录：{Path(args.out)}")
    print("  · 按 Ctrl+C 停止")

    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(
            f"http://127.0.0.1:{port}/" + (f"?token={args.token}" if args.token else "")
        )).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
