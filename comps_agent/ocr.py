"""OCR 兜底调用层：只调用服务器1的内网 PaddleOCR-VL 网关。

``documents.read_document`` 先做本地解析（pypdf / pdfminer / 内置兜底）；只有在
「解析失败」或「抽出来的文本可读性不合格」时，才把**原始字节**发给 OCR 服务，拿回来的
Markdown 再走一遍 ``documents.text_quality`` 体检，通过才算数。

OCR 服务不可用时不会把主流程卡住。

配置（``.env``，前缀 ``COMPS_``，由 ``llm._load_dotenv`` 统一加载）
------------------------------------------------------------------
COMPS_OCR_URL           内网网关地址，如 ``http://10.128.67.9:30031/v1``；留空 = 关闭兜底
COMPS_OCR_TOKEN         Bearer 口令（服务器1 网关 Key）
COMPS_OCR_MODEL         模型名（默认 ``PaddleOCR-VL-15-wZUI``）
COMPS_OCR_PROMPT        识别指令（默认 ``OCR:``）
COMPS_OCR_MAX_TOKENS    单页输出上限（默认 8192）
COMPS_OCR_TIMEOUT       单文件总预算（秒；0 = 不限时）
COMPS_OCR_DPI           渲染 DPI（默认 200）
COMPS_OCR_MAX_PAGES     单文件页数上限（默认 0 = 不设上限）
COMPS_OCR_CACHE         结果缓存目录（默认 ``<仓库>/.cache/ocr``）
COMPS_OCR_ALLOW_PUBLIC  1 = 允许把内部材料发往公网端点（默认 0，只允许内网/组网地址）

只使用标准库；PDF 逐页渲染依赖可选的 PyMuPDF。
"""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import os
import socket
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from . import llm

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CACHE = ROOT / ".cache" / "ocr"

PDF_EXTS = {".pdf"}
IMAGE_EXTS = {
    ".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff",
    ".webp", ".gif", ".heic", ".heif",
}

# Tailscale/组网的 100.64.0.0/10 是「非全局」但**不是** is_private，必须单独列。
MESH_NETWORK = ipaddress.ip_network("100.64.0.0/10")
_PRIVATE_SUFFIXES = (".local", ".ts.net", ".lan", ".internal", ".corp", ".localdomain")


@dataclass
class OcrResult:
    """一次 OCR 调用的结果；失败时 ``error`` 一定有值。"""

    text: str = ""
    pages: int = 0
    engine: str = ""
    elapsed: float = 0.0
    cached: bool = False
    error: str = ""

    @property
    def ok(self) -> bool:
        return bool(self.text.strip()) and not self.error


# --------------------------------------------------------------------------- #
# 配置
# --------------------------------------------------------------------------- #


# 超时预算：配置正数页数上限时按页数缩放；不限页时也默认不限总时长，
# 避免页数取消后又被一个隐藏的固定超时截断。
PER_PAGE_BUDGET = 12.0     # 秒/页，给实测值留一倍余量
UPLOAD_BUDGET = 120.0      # 上传 + 排队
DEFAULT_GATEWAY_MODEL = "PaddleOCR-VL-15-wZUI"
# PaddleOCR-VL 用任务前缀触发对应解析器；"OCR:" 是整页文字/版面的通用入口。
DEFAULT_GATEWAY_PROMPT = "OCR:"


def _budget_for(max_pages: int) -> float:
    if max_pages <= 0:
        return 0.0
    return max(300.0, max_pages * PER_PAGE_BUDGET + UPLOAD_BUDGET)


def _num(name: str, default: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _config() -> dict:
    llm._load_dotenv()  # noqa: SLF001 - 与项目其它模块共用一份 .env 加载
    max_pages = max(0, int(_num("COMPS_OCR_MAX_PAGES", 0)))
    timeout = max(0.0, _num("COMPS_OCR_TIMEOUT", _budget_for(max_pages)))
    url = (os.environ.get("COMPS_OCR_URL") or "").strip().rstrip("/")
    return {
        "url": url,
        "token": (os.environ.get("COMPS_OCR_TOKEN") or "").strip(),
        "provider": "gateway",
        "model": (os.environ.get("COMPS_OCR_MODEL") or DEFAULT_GATEWAY_MODEL).strip(),
        "prompt": (os.environ.get("COMPS_OCR_PROMPT") or DEFAULT_GATEWAY_PROMPT).strip(),
        "max_tokens": max(1, int(_num("COMPS_OCR_MAX_TOKENS", 8192))),
        "timeout": timeout,
        "dpi": int(_num("COMPS_OCR_DPI", 200)),
        "max_pages": max_pages,
        "cache": Path(os.environ.get("COMPS_OCR_CACHE") or DEFAULT_CACHE),
        "allow_public": llm._flag("COMPS_OCR_ALLOW_PUBLIC"),  # noqa: SLF001
    }


def enabled() -> bool:
    """是否配置了 OCR 兜底（只看配置，不发网络请求）。"""

    return bool(_config()["url"])


def supports(name: str, data: bytes) -> bool:
    """这个文件值不值得发过去——服务只做 PDF 和图片。"""

    ext = Path(name).suffix.lower()
    if ext in PDF_EXTS or data[:4] == b"%PDF":
        return True
    if ext in IMAGE_EXTS:
        return True
    return (data[:8] == b"\x89PNG\r\n\x1a\n"
            or data[:3] == b"\xff\xd8\xff"
            or data[:2] == b"BM"
            or data[:6] in (b"GIF87a", b"GIF89a"))


# --------------------------------------------------------------------------- #
# 数据边界：内部材料只允许发往内网 / 组网地址
# --------------------------------------------------------------------------- #


def _ip_is_private(host: str) -> bool:
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if ip.version == 4 and ip in MESH_NETWORK:
        return True
    return ip.is_private or ip.is_loopback or ip.is_link_local


def endpoint_is_private(url: str) -> tuple[bool, str]:
    """把 OCR 地址判定为「内网/组网」还是「公网」。

    主机名会先解析再判断，这样 Tailscale 的 MagicDNS 名字（``xxx.ts.net``）也能正确识别。
    """

    host = (urlparse(url).hostname or "").lower()
    if not host:
        return False, "地址里没有主机名"
    if host == "localhost" or host.endswith(_PRIVATE_SUFFIXES):
        return True, "内网/组网域名"
    try:
        addrs = sorted({info[4][0] for info in socket.getaddrinfo(host, None)})
    except OSError:
        return False, f"无法解析主机名 {host}"
    if addrs and all(_ip_is_private(a) for a in addrs):
        return True, f"内网/组网地址（{', '.join(addrs)}）"
    return False, f"公网地址（{', '.join(addrs)}）"


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #


def health(timeout: float = 5.0) -> dict:
    """探测 PaddleOCR-VL 网关；任何失败都返回 ``ok=False``，不抛异常。"""

    cfg = _config()
    if not cfg["url"]:
        return {"ok": False, "note": "未配置 COMPS_OCR_URL"}
    headers = {"Authorization": f"Bearer {cfg['token']}"} if cfg["token"] else {}
    req = urllib.request.Request(f"{cfg['url']}/models", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            info = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return {"ok": False, "note": f"HTTP {exc.code}"}
    except Exception as exc:  # noqa: BLE001 - 探测不该把调用方拖下水
        return {"ok": False, "note": f"{type(exc).__name__}: {exc}"}
    models = [str(item.get("id") or "") for item in (info.get("data") or [])
              if isinstance(item, dict)]
    return {
        "ok": True,
        "service": "paddleocr-vl-gateway",
        "engine": "paddleocr-vl",
        "engine_version": cfg["model"],
        "models": models,
        "note": "",
    }


def signature(max_age: float = 900.0) -> str:
    """解析器指纹只取决于网关模型和识别参数，绝不受服务在线状态影响。"""

    cfg = _config()
    if not cfg["url"]:
        return "ocr:off"
    digest = hashlib.sha1(
        f"{cfg['model']}|{cfg['prompt']}|{cfg['max_tokens']}".encode("utf-8")
    ).hexdigest()[:8]
    return f"ocr:paddleocr-vl@{cfg['model']}#{digest}"


# --------------------------------------------------------------------------- #
# 结果缓存（键：文件哈希 + dpi + 页数策略；命中还要求引擎指纹一致）
# --------------------------------------------------------------------------- #


def _cache_path(cfg: dict, data: bytes) -> Path:
    digest = hashlib.sha1(data).hexdigest()
    return cfg["cache"] / f"{digest}-{cfg['dpi']}-{cfg['max_pages']}.json"


def _read_cache(path: Path, sig: str) -> OcrResult | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if payload.get("sig") != sig or not payload.get("text"):
        return None
    return OcrResult(text=payload["text"], pages=int(payload.get("pages") or 0),
                     engine=str(payload.get("engine") or ""),
                     elapsed=float(payload.get("elapsed") or 0.0), cached=True)


def _write_cache(path: Path, sig: str, result: OcrResult) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "sig": sig, "engine": result.engine, "pages": result.pages,
            "elapsed": result.elapsed, "text": result.text,
        }, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass  # 缓存写不进去不影响本次结果


# --------------------------------------------------------------------------- #
# 主入口
# --------------------------------------------------------------------------- #


def _short(value, limit: int = 200) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text.strip().replace("\n", " ")[:limit]


_MIME_BY_MAGIC = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
    (b"BM", "image/bmp"),
    (b"II*\x00", "image/tiff"),
    (b"MM\x00*", "image/tiff"),
)


def _detect_mime(name: str, data: bytes) -> str:
    for magic, mime in _MIME_BY_MAGIC:
        if data.startswith(magic):
            return mime
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return {
        ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
        ".gif": "image/gif", ".bmp": "image/bmp", ".webp": "image/webp",
        ".tif": "image/tiff", ".tiff": "image/tiff",
        ".heic": "image/heic", ".heif": "image/heif",
    }.get(Path(name).suffix.lower(), "application/octet-stream")


def _pymupdf():
    try:
        import pymupdf  # type: ignore
        return pymupdf
    except ImportError:
        try:
            import fitz  # type: ignore
            return fitz
        except ImportError as exc:
            raise RuntimeError(
                "gateway OCR 需要 PyMuPDF 把 PDF 渲染成图片："
                "uv pip install --python .venv/bin/python pymupdf"
            ) from exc


def _iter_pdf_pages(data: bytes, dpi: int, max_pages: int):
    """把 PDF 逐页渲染成 PNG（生成器）；页数上限 0 = 不限。"""

    fitz = _pymupdf()
    try:
        doc = fitz.open(stream=data, filetype="pdf")
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"PDF 无法打开：{type(exc).__name__}: {exc}") from exc
    try:
        if doc.needs_pass:
            raise RuntimeError("PDF 已加密，无法渲染")
        total = len(doc)
        limit = total if max_pages <= 0 else min(total, max_pages)
        zoom = max(1.0, float(dpi) / 72.0)
        matrix = fitz.Matrix(zoom, zoom)
        for index in range(limit):
            pix = doc[index].get_pixmap(matrix=matrix, alpha=False)
            yield pix.tobytes("png")
    finally:
        doc.close()


def _pdf_pages(data: bytes, dpi: int, max_pages: int) -> list[bytes]:
    """``_iter_pdf_pages`` 的列表版本（供小文件与测试使用）。"""

    return list(_iter_pdf_pages(data, dpi, max_pages))


def _image_inputs(name: str, data: bytes) -> list[tuple[bytes, str]]:
    mime = _detect_mime(name, data)
    if mime in ("image/png", "image/jpeg"):
        return [(data, mime)]
    # tiff / bmp / webp / heic 等格式先借 PyMuPDF 转成 PNG 再发；没有依赖时给出明确原因。
    try:
        fitz = _pymupdf()
        doc = fitz.open(stream=data)
        try:
            pix = doc[0].get_pixmap(alpha=False)
            return [(pix.tobytes("png"), "image/png")]
        finally:
            doc.close()
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"图片格式 {mime} 需要先转成 PNG：{exc}") from exc


def _content_text(message: dict) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict):
                text = item.get("text")
                if isinstance(text, str):
                    parts.append(text)
            elif isinstance(item, str):
                parts.append(item)
        return "\n".join(parts)
    return ""


def _clean_markdown(text: str) -> str:
    text = (text or "").strip()
    if text.startswith("```") and text.endswith("```"):
        lines = text.splitlines()
        if len(lines) >= 3:
            return "\n".join(lines[1:-1]).strip()
    return text


def _gateway_page(cfg: dict, image: bytes, mime: str, deadline: float | None) -> str:
    b64 = base64.b64encode(image).decode("ascii")
    payload = {
        "model": cfg["model"],
        "messages": [{
            "role": "user",
            "content": [
                {"type": "image_url",
                 "image_url": {"url": f"data:{mime};base64,{b64}"}},
                {"type": "text", "text": cfg["prompt"]},
            ],
        }],
        "max_tokens": cfg["max_tokens"],
        "temperature": 0,
        "stream": False,
    }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    url = f"{cfg['url']}/chat/completions"
    last_error = "未知错误"
    for attempt in range(3):
        timeout = 300.0
        if deadline is not None:
            remaining = deadline - time.time()
            if remaining <= 1:
                raise RuntimeError("等待超时")
            timeout = min(timeout, remaining)
        req = urllib.request.Request(
            url, data=body,
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {cfg['token']}"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            choices = data.get("choices") or []
            if not choices:
                raise RuntimeError(f"响应缺少 choices：{_short(data)}")
            message = choices[0].get("message") or {}
            text = _content_text(message)
            if not text.strip() and str(message.get("reasoning_content") or "").strip():
                raise RuntimeError("模型只返回了推理内容，正文为空")
            return _clean_markdown(text)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "ignore")[:300]
            last_error = f"HTTP {exc.code}：{detail.strip() or _short(exc.reason)}"
            if exc.code in (429, 500, 502, 503, 504) and attempt < 2:
                time.sleep(2.0 * (attempt + 1))
                continue
            raise RuntimeError(last_error) from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            if attempt < 2:
                time.sleep(2.0 * (attempt + 1))
                continue
            raise RuntimeError(last_error) from exc
    raise RuntimeError(last_error)


def _ocr_gateway(cfg: dict, name: str, data: bytes, started: float) -> OcrResult:
    deadline = started + cfg["timeout"] if cfg["timeout"] > 0 else None
    try:
        if Path(name).suffix.lower() in PDF_EXTS or data[:4] == b"%PDF":
            images = ((blob, "image/png") for blob in
                      _iter_pdf_pages(data, cfg["dpi"], cfg["max_pages"]))
        else:
            images = iter(_image_inputs(name, data))
        texts: list[str] = []
        pages = 0
        for pages, (blob, mime) in enumerate(images, start=1):
            text = _gateway_page(cfg, blob, mime, deadline)
            if not text.strip():
                return OcrResult(error=f"第 {pages} 页没有识别出文字")
            texts.append(f"<!-- page {pages} -->\n{text}")
        if pages == 0:
            return OcrResult(error="PDF 没有可渲染的页面")
        if pages == 1:
            texts[0] = texts[0].split("\n", 1)[1] if "\n" in texts[0] else texts[0]
        return OcrResult(
            text="\n\n".join(texts),
            pages=pages,
            engine=f"paddleocr-vl:{cfg['model']}",
            elapsed=time.time() - started,
        )
    except Exception as exc:  # noqa: BLE001 - OCR 兜底永不抛异常
        return OcrResult(error=f"gateway OCR 失败：{exc}")


def ocr_bytes(name: str, data: bytes, *, use_cache: bool = True) -> OcrResult:
    """把一份文件交给 PaddleOCR-VL 网关，返回文本或失败原因。永不抛异常。"""

    cfg = _config()
    if not cfg["url"]:
        return OcrResult(error="未配置 COMPS_OCR_URL")
    if not supports(name, data):
        return OcrResult(error=f"OCR 只处理 PDF / 图片，跳过 {Path(name).suffix or '无扩展名'}")

    allowed, why = endpoint_is_private(cfg["url"])
    if not allowed and not cfg["allow_public"]:
        return OcrResult(error=(f"数据边界：拒绝把内部材料发往{why}（{cfg['url']}）；"
                                "确需外发请显式设置 COMPS_OCR_ALLOW_PUBLIC=1"))

    sig = signature()
    cache_path = _cache_path(cfg, data)
    if use_cache:
        hit = _read_cache(cache_path, sig)
        if hit is not None:
            return hit

    result = _ocr_gateway(cfg, name, data, time.time())
    if use_cache and result.ok:
        _write_cache(cache_path, sig, result)
    return result


def ocr_file(path: str | Path, *, use_cache: bool = True) -> OcrResult:
    path = Path(path)
    try:
        data = path.read_bytes()
    except OSError as exc:
        return OcrResult(error=f"无法读取文件：{exc}")
    return ocr_bytes(path.name, data, use_cache=use_cache)


def _main(argv: list[str]) -> int:
    """手工排查用：``python -m comps_agent.ocr <文件> [--no-cache]``。"""

    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 2
    args = [a for a in argv if not a.startswith("--")]
    result = ocr_file(args[0], use_cache="--no-cache" not in argv)
    print("health :", json.dumps(health(), ensure_ascii=False))
    print("签名   :", signature())
    if not result.ok:
        print("失败   :", result.error)
        return 1
    print(f"完成   : {result.pages} 页 / {len(result.text)} 字符 / "
          f"{result.elapsed:.1f}s / {result.engine}"
          + ("（缓存命中）" if result.cached else ""))
    print("---- 正文前 500 字 ----")
    print(result.text[:500])
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
