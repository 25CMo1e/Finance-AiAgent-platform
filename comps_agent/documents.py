"""Collect and read the material a target company hands over.

In real engagements the target (or the deal team) sends a folder of material:
a company introduction deck, a business/financial summary, product one-pagers,
industry notes. Those files are often the *only* first-party description of a
private company, and they frequently mention competitors in the same industry.

This module turns a set of files into plain text so the model can read them
*before* the comps plan is fixed, and records which file each fact came from.
Extraction is standard-library first:

* text / markdown / csv / json / html / RTF / ODF / EPUB / OFD / email -> decoded
  or parsed directly;
* ``.docx`` / ``.xlsx`` / ``.pptx`` (and macro/template variants) -> the OOXML
  container is opened and text runs / table cells are pulled out;
* ``.pdf`` -> ``pypdf`` / ``PyPDF2`` / ``pdfminer`` when installed, otherwise a
  best-effort inflate + text-operator scan;
* images -> the configured OCR service; scanned / image-only PDFs also fall back
  to OCR so they are not silently treated as empty;
* legacy ``.doc/.xls/.ppt/.wps/.et/.dps`` -> LibreOffice when available, macOS
  ``textutil`` for Word, then a read-only OLE text fallback;
* iWork packages -> their Quick Look preview (PDF/image) is parsed or OCR'd.

Archives are expanded by the knowledge-base layer before files are indexed.
"""

from __future__ import annotations

import html as html_lib
import io
import os
import re
import shutil
import struct
import subprocess
import tempfile
import unicodedata
import zlib
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from . import llm

# 解析质量门槛：PDF 子集字体 / CID 编码、扫描件、编码猜错，都可能抽出"看着有内容、
# 其实是字形码"的乱码。坏字符（替换符 / 控制符 / 私用区 / 未分配码位）占比过高，
# 或有效字符占比过低，就判定为解析失败 —— 这种文本宁可不入库，也不能当答案引出来。
TEXT_BAD_RATIO_LIMIT = 0.06
TEXT_MIN_WORD_RATIO = 0.30

_BAD_CATEGORIES = {"Cc", "Co", "Cs", "Cn"}


def text_quality(text: str) -> dict:
    """给解析出来的文本做「可读性体检」（纯标准库，结果可复现）。

    返回坏字符占比、有效字符占比、中文占比，以及 ``readable`` 与中文原因。
    用来判断一段解析结果能不能进知识库、能不能交给模型。
    """

    text = text or ""
    chars = len(text)
    if not chars:
        return {"chars": 0, "bad_ratio": 0.0, "word_ratio": 0.0, "cjk_ratio": 0.0,
                "readable": False, "reason": "空文本"}
    if all(ch.isspace() for ch in text):
        return {"chars": chars, "bad_ratio": 0.0, "word_ratio": round(1.0, 4),
                "cjk_ratio": 0.0, "readable": False, "reason": "只有空白字符"}

    bad = word = cjk = 0
    for ch in text:
        if ch == "\ufffd":
            bad += 1
        elif ch not in "\n\r\t " and unicodedata.category(ch) in _BAD_CATEGORIES:
            bad += 1
        if (ch.isalnum() or ch.isspace()
                or "\u3000" <= ch <= "\u303f" or "\uff00" <= ch <= "\uffef"):
            word += 1
        if "\u4e00" <= ch <= "\u9fff":
            cjk += 1

    bad_ratio = bad / chars
    word_ratio = word / chars
    if chars < 20:                      # 太短不做重判（例如单个表格单元格）
        readable = bad_ratio <= 0.30
    else:
        readable = bad_ratio <= TEXT_BAD_RATIO_LIMIT and word_ratio >= TEXT_MIN_WORD_RATIO
    reason = ""
    if not readable:
        reason = (f"坏字符占比 {bad_ratio:.0%}" if bad_ratio > TEXT_BAD_RATIO_LIMIT
                  else f"有效字符占比过低 {word_ratio:.0%}")
    return {"chars": chars, "bad_ratio": round(bad_ratio, 4),
            "word_ratio": round(word_ratio, 4), "cjk_ratio": round(cjk / chars, 4),
            "readable": readable, "reason": reason}

TEXT_EXTS = {
    ".txt", ".md", ".markdown", ".text", ".log", ".rst",
    ".xml", ".yaml", ".yml", ".ini", ".conf", ".cfg", ".toml",
    ".sql", ".py", ".js", ".ts", ".css", ".scss", ".sh", ".bat",
    ".ps1", ".tex", ".srt", ".vtt", ".properties", ".svg",
}
DATA_EXTS = {".csv", ".tsv", ".json", ".jsonl", ".ndjson"}
SQLITE_EXTS = {".db", ".sqlite", ".sqlite3"}
HTML_EXTS = {".html", ".htm", ".xhtml"}
OOXML_EXTS = {
    ".docx", ".docm", ".dotx", ".xlsx", ".xlsm", ".xltx",
    ".pptx", ".pptm", ".potx",
}
PDF_EXTS = {".pdf"}
IMAGE_EXTS = {
    ".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff",
    ".webp", ".gif", ".heic", ".heif",
}
RTF_EXTS = {".rtf"}
ODF_EXTS = {".odt", ".ods", ".odp"}
EBOOK_EXTS = {".epub", ".ofd"}
EMAIL_EXTS = {".eml", ".mht", ".mhtml"}
LEGACY_OFFICE_EXTS = {".doc", ".xls", ".ppt", ".wps", ".et", ".dps"}
OLE_EXTS = LEGACY_OFFICE_EXTS | {".msg"}
APPLE_EXTS = {".pages", ".numbers", ".key"}

SUPPORTED_EXTS = (
    TEXT_EXTS | DATA_EXTS | HTML_EXTS | OOXML_EXTS | PDF_EXTS
    | IMAGE_EXTS | RTF_EXTS | ODF_EXTS | EBOOK_EXTS | EMAIL_EXTS
    | LEGACY_OFFICE_EXTS | OLE_EXTS | APPLE_EXTS | SQLITE_EXTS
)

# Per-file and total character caps for the model payload. A company intro is
# rarely longer than this; the caps keep a stray 200-page annual report from
# blowing up the context (and the API bill).
PER_FILE_CHARS = 16000
TOTAL_CHARS = 64000


@dataclass
class DocText:
    """One file, reduced to plain text (or a reason it could not be)."""

    name: str
    kind: str = ""
    text: str = ""
    ok: bool = False
    note: str = ""
    pages: int = 0          # PDF 才有的页数；用来判断文字层是不是"每页只有几个字"

    @property
    def chars(self) -> int:
        return len(self.text)

    def meta(self) -> dict:
        return {
            "name": self.name,
            "kind": self.kind,
            "chars": self.chars,
            "ok": self.ok,
            "note": self.note,
            "pages": self.pages,
        }


@dataclass
class DocumentInsight:
    """Structured reading of the target-provided material."""

    target: dict = field(default_factory=dict)
    companies: list[dict] = field(default_factory=list)
    summary: str = ""
    key_points: list[str] = field(default_factory=list)
    files: list[dict] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not (self.target or self.companies or self.summary or self.key_points)

    def to_dict(self) -> dict:
        return {
            "target": self.target,
            "companies": self.companies,
            "summary": self.summary,
            "key_points": self.key_points,
            "files": self.files,
            "warnings": self.warnings,
        }

    @classmethod
    def from_dict(cls, data: dict | None) -> "DocumentInsight":
        data = data or {}
        return cls(
            target=dict(data.get("target") or {}),
            companies=list(data.get("companies") or []),
            summary=str(data.get("summary") or ""),
            key_points=[str(p) for p in (data.get("key_points") or [])],
            files=list(data.get("files") or []),
            warnings=[str(w) for w in (data.get("warnings") or [])],
        )


# --------------------------------------------------------------------------- #
# Plain-text extraction
# --------------------------------------------------------------------------- #


def _decode(data: bytes) -> str:
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return data.decode("utf-16")
        except UnicodeDecodeError:
            pass
    for enc in ("utf-8", "utf-8-sig", "gb18030", "big5", "latin-1"):
        try:
            return data.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", "ignore")


_SCRIPT_STYLE = re.compile(r"<(script|style)\b.*?</\1>", re.S | re.I)
_TAG = re.compile(r"<[^>]+>")


def _strip_html(text: str) -> str:
    text = _SCRIPT_STYLE.sub(" ", text)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"</(p|div|tr|li|h[1-6])>", "\n", text, flags=re.I)
    text = _TAG.sub(" ", text)
    text = html_lib.unescape(text)
    text = re.sub(r"[ \t\u00a0]+", " ", text)
    text = re.sub(r"\n\s*\n\s*\n+", "\n\n", text)
    return text.strip()


# --------------------------------------------------------------------------- #
# 常见“非纯文本”格式：RTF / ODF / EPUB / OFD / 邮件 / 旧版 Office
# --------------------------------------------------------------------------- #

_RTF_SKIP_DESTS = {
    "fonttbl", "colortbl", "stylesheet", "info", "pict", "object",
    "header", "footer", "footnote", "annotation", "themedata",
    "colorschememapping", "datastore", "latentstyles", "rsidtbl",
    "generator", "xmlnstbl", "listtable", "listoverridetable",
}
_RTF_TOKEN = re.compile(
    r"\\([A-Za-z]+)(-?\d+)? ?|\\'([0-9A-Fa-f]{2})|\\([\\{}])|([{}])|"
    r"\\([^A-Za-z])|(\r?\n)|([^\\{}\r\n]+)", re.S
)


def _rtf_to_text(data: bytes) -> str:
    """Best-effort RTF text extraction (standard library only)."""

    raw = data.decode("latin-1", "ignore")
    match = re.search(r"\\ansicpg(\d+)", raw)
    encoding = f"cp{match.group(1)}" if match else "cp1252"
    try:
        " ".encode(encoding)
    except LookupError:
        encoding = "cp1252"

    out: list[str] = []
    byte_buf = bytearray()
    groups: list[tuple[bool, int]] = []
    skip = False
    uc_skip = 1
    pending_skip = 0

    def flush_bytes() -> None:
        nonlocal byte_buf
        if byte_buf:
            out.append(byte_buf.decode(encoding, "ignore"))
            byte_buf = bytearray()

    for match in _RTF_TOKEN.finditer(raw):
        word, arg, hex_byte, escaped, brace, symbol, newline, plain = match.groups()
        if pending_skip:
            if plain is not None:
                cut = min(pending_skip, len(plain))
                pending_skip -= cut
                plain = plain[cut:]
                if not plain:
                    continue
            else:
                pending_skip -= 1
                continue
        if brace == "{":
            groups.append((skip, uc_skip))
            continue
        if brace == "}":
            flush_bytes()
            if groups:
                skip, uc_skip = groups.pop()
            continue
        if plain is not None:
            flush_bytes()
            if not skip:
                out.append(plain)
            continue
        if hex_byte is not None:
            if not skip:
                byte_buf.append(int(hex_byte, 16))
            continue
        flush_bytes()
        if escaped is not None:
            if not skip:
                out.append(escaped)
            continue
        if symbol is not None:
            if symbol == "*":
                skip = True
            elif not skip and symbol in "\\{}":
                out.append(symbol)
            continue
        if newline is not None:
            continue
        if word is None:
            continue
        if word in _RTF_SKIP_DESTS:
            skip = True
            continue
        if skip:
            continue
        if word in ("par", "line", "row"):
            out.append("\n")
        elif word == "tab":
            out.append("\t")
        elif word in ("uc",):
            try:
                uc_skip = max(0, int(arg or 1))
            except ValueError:
                uc_skip = 1
        elif word == "u":
            try:
                code = int(arg or 0)
            except ValueError:
                code = 0
            if code < 0:
                code += 65536
            out.append(chr(code))
            pending_skip = uc_skip
        elif word in ("emdash", "endash", "bullet"):
            out.append({"emdash": "—", "endash": "–", "bullet": "•"}[word])
        elif word == "bin":
            try:
                pending_skip = max(0, int(arg or 0))
            except ValueError:
                pending_skip = 0
        elif word in ("lquote", "rquote", "ldblquote", "rdblquote"):
            out.append({"lquote": "‘", "rquote": "’",
                        "ldblquote": "“", "rdblquote": "”"}[word])

    flush_bytes()
    text = "".join(out).replace("\x00", "")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _zip_container(data: bytes) -> zipfile.ZipFile | None:
    try:
        return zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, ValueError):
        return None


def _extract_odf(data: bytes, ext: str) -> tuple[str, str]:
    zf = _zip_container(data)
    if zf is None:
        return "", "不是有效的 OpenDocument 文件（zip 容器损坏）"
    try:
        xml = zf.read("content.xml").decode("utf-8", "ignore")
    except (KeyError, zipfile.BadZipFile):
        return "", "OpenDocument 缺少 content.xml"
    if ext == ".ods":
        rows: list[str] = []
        for row in re.findall(r"<table:table-row\b.*?</table:table-row>", xml, re.S):
            cells: list[str] = []
            for cell in re.findall(r"<table:table-cell\b.*?</table:table-cell>", row, re.S):
                pieces = re.findall(r"<text:p\b.*?</text:p>", cell, re.S)
                text = " ".join(_strip_html(p) for p in pieces).strip()
                if text:
                    cells.append(text)
            if cells:
                rows.append("\t".join(cells))
        return "\n".join(rows), "" if rows else "表格里没有可提取的文字"
    xml = re.sub(r"</text:(?:p|h|list-item)>", "\n", xml)
    text = _strip_html(xml)
    return text, "" if text else "文档里没有可提取的文字"


def _extract_epub(data: bytes) -> tuple[str, str]:
    zf = _zip_container(data)
    if zf is None:
        return "", "不是有效的 EPUB 文件（zip 容器损坏）"
    parts: list[str] = []
    for name in sorted(zf.namelist()):
        if not name.lower().endswith((".xhtml", ".html", ".htm")):
            continue
        try:
            html = zf.read(name).decode("utf-8", "ignore")
        except (KeyError, zipfile.BadZipFile):
            continue
        text = _strip_html(html)
        if text:
            parts.append(text)
    return "\n\n".join(parts), "" if parts else "EPUB 里没有可提取的文字"


def _extract_ofd(data: bytes) -> tuple[str, str]:
    zf = _zip_container(data)
    if zf is None:
        return "", "不是有效的 OFD 文件（zip 容器损坏）"
    parts: list[str] = []
    for name in sorted(zf.namelist()):
        if not name.lower().endswith(".xml"):
            continue
        try:
            xml = zf.read(name).decode("utf-8", "ignore")
        except (KeyError, zipfile.BadZipFile):
            continue
        codes = re.findall(r"<ofd:TextCode\b[^>]*>(.*?)</ofd:TextCode>", xml, re.S)
        if codes:
            parts.append("\n".join(html_lib.unescape(_TAG.sub("", c)).strip()
                                   for c in codes if c.strip()))
        else:
            text = _strip_html(xml)
            if text:
                parts.append(text)
    return "\n".join(parts), "" if parts else "OFD 里没有可提取的文字"


def _extract_email(data: bytes) -> tuple[str, str]:
    """EML / MHT / MHTML：取正文，跳过附件。"""

    import email
    from email import policy

    try:
        message = email.message_from_bytes(data, policy=policy.default)
    except Exception as exc:  # noqa: BLE001
        return "", f"邮件解析失败：{type(exc).__name__}"
    parts: list[str] = []
    subject = str(message.get("Subject") or "").strip()
    if subject:
        parts.append(f"主题：{subject}")
    attachments = 0
    for part in message.walk():
        if part.is_multipart():
            continue
        ctype = (part.get_content_type() or "").lower()
        filename = part.get_filename()
        if filename and ctype not in ("text/plain", "text/html"):
            if attachments >= 10:
                continue
            suffix = Path(filename).suffix.lower()
            if suffix in EMAIL_EXTS:
                continue
            payload = part.get_payload(decode=True) or b""
            if not payload:
                continue
            inner = _read_document_raw(Path(filename), payload)
            if not inner.ok:
                fallback, _ = _try_ocr(Path(filename), payload)
                if fallback is not None:
                    inner = fallback
            if inner.ok and inner.text.strip():
                parts.append(f"【附件：{filename}】\n{inner.text.strip()}")
                attachments += 1
            continue
        if ctype not in ("text/plain", "text/html"):
            continue
        try:
            body = part.get_content()
        except Exception:  # noqa: BLE001
            payload = part.get_payload(decode=True) or b""
            body = payload.decode(part.get_content_charset() or "utf-8", "ignore")
        if not isinstance(body, str):
            body = str(body)
        if ctype == "text/html":
            body = _strip_html(body)
        if body.strip():
            parts.append(body.strip())
    return "\n\n".join(parts), "" if parts else "邮件里没有可提取的正文"


def _extract_sqlite(data: bytes) -> tuple[str, str]:
    """把 SQLite 数据库里的表导成可检索的 TSV 文本（只读）。"""

    import sqlite3

    tmp = Path(tempfile.mkdtemp(prefix="comps-sqlite-"))
    try:
        path = tmp / "data.db"
        path.write_bytes(data)
        try:
            con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
        except sqlite3.DatabaseError as exc:
            return "", f"SQLite 打开失败：{type(exc).__name__}"
        parts: list[str] = []
        try:
            tables = [row[0] for row in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()]
            for table in tables[:200]:
                quoted = '"' + str(table).replace('"', '""') + '"'
                columns = [row[1] for row in con.execute(f"PRAGMA table_info({quoted})")]
                if not columns:
                    continue
                parts.append(f"【表：{table}】")
                parts.append("\t".join(str(c) for c in columns))
                try:
                    rows = con.execute(f"SELECT * FROM {quoted} LIMIT 500").fetchall()
                except sqlite3.DatabaseError:
                    rows = []
                for row in rows:
                    parts.append("\t".join("" if v is None else str(v) for v in row))
                    if sum(len(p) for p in parts) > 200_000:
                        break
                if sum(len(p) for p in parts) > 200_000:
                    break
        except sqlite3.DatabaseError as exc:
            return "\n".join(parts), f"SQLite 读取部分失败：{type(exc).__name__}"
        finally:
            con.close()
        text = "\n".join(parts).strip()
        return text, "" if text else "SQLite 数据库里没有可提取的表"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _extract_iwork(data: bytes) -> tuple[str, str]:
    """Pages / Numbers / Keynote：优先读包内 Quick Look 预览（PDF/图片）。"""

    zf = _zip_container(data)
    if zf is None:
        return "", "不是有效的 iWork 文件（zip 容器损坏）"
    names = zf.namelist()
    preview_pdf = next((n for n in names if n.lower().endswith("preview.pdf")), None)
    preview_img = next((n for n in names if n.lower().endswith(
        ("preview.jpg", "preview.jpeg", "preview.png"))), None)
    if preview_pdf:
        try:
            blob = zf.read(preview_pdf)
        except KeyError:
            blob = b""
        if blob:
            text, note, pages = _extract_pdf("preview.pdf", blob)
            if text.strip() and text_quality(text)["readable"]:
                return text, "iWork 预览版 PDF 解析"
            from . import ocr

            if ocr.enabled() and ocr.supports("preview.pdf", blob):
                result = ocr.ocr_bytes("preview.pdf", blob)
                if result.ok:
                    return result.text, f"iWork 预览版 OCR（{result.engine or '远程 OCR'}）"
            return text, note or "iWork 预览版里没有可提取的文字"
    if preview_img:
        try:
            blob = zf.read(preview_img)
        except KeyError:
            blob = b""
        from . import ocr

        if blob and ocr.enabled() and ocr.supports(preview_img, blob):
            result = ocr.ocr_bytes("preview.jpg", blob)
            if result.ok:
                return result.text, f"iWork 预览图 OCR（{result.engine or '远程 OCR'}）"
        return "", "iWork 文件只有预览图，OCR 未得到可用文字"
    return "", "iWork 文件没有可直接读取的预览版；请导出 PDF 后重新入库"


def _find_soffice() -> str:
    candidates = [
        os.environ.get("COMPS_SOFFICE", ""),
        shutil.which("soffice") or "",
        shutil.which("libreoffice") or "",
        "/Applications/LibreOffice.app/Contents/MacOS/soffice",
        "/usr/local/bin/soffice",
        "/opt/homebrew/bin/soffice",
    ]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return str(candidate)
    return ""


def _convert_with_soffice(path: Path, ext: str, data: bytes) -> tuple[str, str]:
    soffice = _find_soffice()
    if not soffice:
        return "", "未找到 LibreOffice"
    target = {".doc": "docx", ".wps": "docx", ".xls": "xlsx",
              ".et": "xlsx", ".ppt": "pptx", ".dps": "pptx"}.get(ext)
    if not target:
        return "", ""
    tmp = Path(tempfile.mkdtemp(prefix="comps-office-"))
    try:
        src = tmp / f"source{ext}"
        src.write_bytes(data)
        profile = tmp / "profile"
        profile.mkdir()
        env = dict(os.environ)
        cmd = [
            soffice, "--headless", "--norestore", "--nolockcheck",
            f"-env:UserInstallation={profile.as_uri()}",
            "--convert-to", target, "--outdir", str(tmp), str(src),
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=60, env=env)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return "", f"LibreOffice 转换失败：{type(exc).__name__}"
        out = tmp / f"source.{target}"
        if not out.is_file():
            matches = sorted(tmp.glob(f"*.{target}"))
            out = matches[0] if matches else out
        if not out.is_file():
            detail = (proc.stderr or proc.stdout or b"").decode("utf-8", "ignore")[-200:]
            return "", f"LibreOffice 没有产出文件{('：' + detail) if detail else ''}"
        out_data = out.read_bytes()
        text, note = _extract_ooxml(out.name, out_data)
        if len(text.strip()) < 30:
            media_text, media_note = _extract_ooxml_media_ocr(out.name, out_data)
            if media_text:
                text = (text + "\n\n" + media_text).strip()
                note = "；".join(x for x in (note, media_note) if x)
        return text, note or "旧版 Office 已通过 LibreOffice 转成新格式解析"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _convert_with_textutil(path: Path, data: bytes) -> tuple[str, str]:
    textutil = shutil.which("textutil")
    if not textutil:
        return "", "当前系统没有 textutil"
    tmp = Path(tempfile.mkdtemp(prefix="comps-textutil-"))
    try:
        src = tmp / f"source{path.suffix.lower() or '.doc'}"
        src.write_bytes(data)
        try:
            proc = subprocess.run(
                [textutil, "-convert", "txt", "-encoding", "UTF-8",
                 "-stdout", "--", str(src)],
                capture_output=True, timeout=90,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return "", f"textutil 转换失败：{type(exc).__name__}"
        if proc.returncode != 0:
            detail = (proc.stderr or b"").decode("utf-8", "ignore")[-200:]
            return "", f"textutil 转换失败{('：' + detail) if detail else ''}"
        text = proc.stdout.decode("utf-8", "ignore").strip()
        return text, "旧版 Word 已通过 textutil 转换解析"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


_OLE_MAGIC = b"\xD0\xCF\x11\xE0\xA1\xB1\x1A\xE1"


def _u16(blob: bytes, offset: int) -> int:
    return int.from_bytes(blob[offset:offset + 2], "little") if offset + 2 <= len(blob) else 0


def _u32(blob: bytes, offset: int) -> int:
    return int.from_bytes(blob[offset:offset + 4], "little") if offset + 4 <= len(blob) else 0


def _ole_streams(data: bytes) -> dict[str, bytes]:
    """Read streams from an OLE compound file (legacy .doc/.xls/.ppt/.msg).

    仅用标准库。只做只读解析，遇到损坏结构就返回已读到的部分，绝不抛异常。
    """

    if not data.startswith(_OLE_MAGIC) or len(data) < 512:
        return {}
    try:
        sector_size = 1 << _u16(data, 30)
        mini_size = 1 << _u16(data, 32)
        major = _u16(data, 26)
        num_fat = _u32(data, 44)
        dir_start = _u32(data, 48)
        mini_cutoff = _u32(data, 56)
        minifat_start = _u32(data, 60)
        num_minifat = _u32(data, 64)
        difat_start = _u32(data, 68)
        num_difat = _u32(data, 72)
        if sector_size < 128 or sector_size > 1 << 20:
            return {}

        def sector(index: int) -> bytes:
            offset = (index + 1) * sector_size
            return data[offset:offset + sector_size]

        fat_ids = [_u32(data, 76 + 4 * i) for i in range(109)]
        current, guard = difat_start, 0
        while current not in (0xFFFFFFFE, 0xFFFFFFFF) and guard < num_difat + 8:
            blob = sector(current)
            if len(blob) < sector_size:
                break
            entries = [_u32(blob, 4 * i) for i in range(sector_size // 4)]
            fat_ids.extend(entries[:-1])
            current = entries[-1]
            guard += 1
        fat_ids = [i for i in fat_ids if i not in (0xFFFFFFFF, 0xFFFFFFFE)]
        if num_fat:
            fat_ids = fat_ids[:num_fat]
        fat: list[int] = []
        for index in fat_ids:
            blob = sector(index)
            fat.extend(_u32(blob, 4 * i) for i in range(sector_size // 4))

        def chain(start: int, table: list[int]) -> list[int]:
            out: list[int] = []
            seen: set[int] = set()
            current = start
            while (current not in (0xFFFFFFFE, 0xFFFFFFFF)
                   and current < len(table) and current not in seen and len(out) < 100000):
                seen.add(current)
                out.append(current)
                current = table[current]
            return out

        def read_chain(start: int, size: int = 0, table: list[int] | None = None) -> bytes:
            table = fat if table is None else table
            chunks = [sector(i) for i in chain(start, table)]
            blob = b"".join(chunks)
            return blob[:size] if size else blob

        directory = read_chain(dir_start)
        entries: list[tuple[str, int, int, int]] = []
        for offset in range(0, max(0, len(directory) - 127), 128):
            entry = directory[offset:offset + 128]
            name_len = _u16(entry, 64)
            if name_len < 2 or name_len > 64:
                continue
            name = entry[:name_len - 2].decode("utf-16-le", "ignore")
            kind = entry[66]
            start = _u32(entry, 116)
            size = _u32(entry, 120)
            if major >= 4:
                size |= _u32(entry, 124) << 32
            entries.append((name, kind, start, size))

        root = next((entry for entry in entries if entry[1] == 5), None)
        mini_stream = read_chain(root[2]) if root else b""
        minifat: list[int] = []
        if num_minifat:
            mf = read_chain(minifat_start)
            minifat = [_u32(mf, 4 * i) for i in range(len(mf) // 4)]

        def read_mini(start: int, size: int) -> bytes:
            chunks = []
            for index in chain(start, minifat):
                offset = index * mini_size
                chunks.append(mini_stream[offset:offset + mini_size])
            return b"".join(chunks)[:size]

        out: dict[str, bytes] = {}
        for name, kind, start, size in entries:
            if kind != 2 or not size:
                continue
            if mini_stream and size < mini_cutoff:
                out[name] = read_mini(start, size)
            else:
                out[name] = read_chain(start, size)
        return out
    except (IndexError, ValueError, OverflowError):
        return {}


def _text_char(ch: str) -> bool:
    if ch in "\r\n\t":
        return True
    if not ch.isprintable():
        return False
    return ch.isalnum() or unicodedata.category(ch)[0] in {"P", "S"}


def _strings_from_ole(blob: bytes, min_len: int = 4) -> list[str]:
    """Pull readable UTF-16 and single-byte runs out of a binary stream."""

    out: list[str] = []
    for offset in (0, 1):
        buf: list[str] = []
        for i in range(offset, len(blob) - 1, 2):
            ch = chr(blob[i] | (blob[i + 1] << 8))
            if _text_char(ch):
                buf.append(ch)
            else:
                if len(buf) >= min_len:
                    out.append("".join(buf).strip())
                buf = []
        if len(buf) >= min_len:
            out.append("".join(buf).strip())

    text = blob.decode("cp1252", "ignore")
    for match in re.finditer(r"[ -~\u00a0-\u00ff\r\n\t]{%d,}" % max(8, min_len), text):
        value = match.group(0).strip()
        if value and any(c.isalnum() for c in value):
            out.append(value)

    cleaned: list[str] = []
    seen: set[str] = set()
    for value in out:
        value = re.sub(r"\s+", " ", value).strip()
        if len(value) < min_len or value in seen:
            continue
        if not any(ch.isalnum() or "\u4e00" <= ch <= "\u9fff" for ch in value):
            continue
        seen.add(value)
        cleaned.append(value)
        if sum(len(x) for x in cleaned) > 200_000:
            break
    return cleaned


class _SstReader:
    """Segment-aware reader for BIFF8 SST + CONTINUE records."""

    def __init__(self, segments: list[bytes]):
        self.segments = [s for s in segments if s]
        self.index = 0
        self.pos = 0

    def take(self, count: int) -> bytes:
        out = bytearray()
        while count > 0 and self.index < len(self.segments):
            segment = self.segments[self.index]
            if self.pos >= len(segment):
                self.index += 1
                self.pos = 0
                continue
            size = min(count, len(segment) - self.pos)
            out += segment[self.pos:self.pos + size]
            self.pos += size
            count -= size
        return bytes(out)

    def chars(self, count: int, wide: bool) -> str:
        out: list[str] = []
        produced = 0
        while produced < count and self.index < len(self.segments):
            segment = self.segments[self.index]
            if self.pos >= len(segment):
                self.index += 1
                self.pos = 0
                if self.index >= len(self.segments):
                    break
                option = self.take(1)
                if not option:
                    break
                wide = bool(option[0] & 0x01)
                continue
            remain = count - produced
            if wide:
                size = min(remain, (len(segment) - self.pos) // 2)
                if size <= 0:
                    self.pos += 1
                    continue
                out.append(segment[self.pos:self.pos + 2 * size].decode("utf-16le", "ignore"))
                self.pos += 2 * size
                produced += size
            else:
                size = min(remain, len(segment) - self.pos)
                out.append(segment[self.pos:self.pos + size].decode("latin-1", "ignore"))
                self.pos += size
                produced += size
        return "".join(out)


def _biff_sst(segments: list[bytes]) -> list[str]:
    reader = _SstReader(segments)
    reader.take(8)  # total strings + unique strings
    strings: list[str] = []
    while len(strings) < 100_000:
        length = reader.take(2)
        if len(length) < 2:
            break
        count = int.from_bytes(length, "little")
        flag = reader.take(1)
        if not flag:
            break
        flags = flag[0]
        rich = 0
        phonetic = 0
        if flags & 0x08:
            raw = reader.take(2)
            rich = int.from_bytes(raw, "little") if len(raw) == 2 else 0
        if flags & 0x04:
            raw = reader.take(4)
            phonetic = int.from_bytes(raw, "little") if len(raw) == 4 else 0
        strings.append(reader.chars(count, bool(flags & 0x01)))
        if rich:
            reader.take(rich * 4)
        if phonetic:
            reader.take(phonetic)
    return strings


def _biff_string(data: bytes, pos: int, length_bytes: int = 2) -> tuple[str, int]:
    if pos + length_bytes + 1 > len(data):
        return "", pos
    count = int.from_bytes(data[pos:pos + length_bytes], "little")
    pos += length_bytes
    flags = data[pos]
    pos += 1
    if flags & 0x01:
        end = pos + count * 2
        return data[pos:end].decode("utf-16le", "ignore"), end
    end = pos + count
    return data[pos:end].decode("latin-1", "ignore"), end


def _biff_number(value: float) -> str:
    if abs(value - round(value)) < 1e-9:
        return str(int(round(value)))
    return f"{value:.10g}"


def _biff_rk(raw: int) -> float:
    if raw & 0x02:
        value = raw >> 2
        if value & 0x20000000:
            value -= 0x40000000
        number = float(value)
    else:
        bits = (raw & 0xFFFFFFFC) << 32
        number = struct.unpack("<d", struct.pack("<Q", bits))[0]
    return number / 100.0 if raw & 0x01 else number


def _extract_xls_biff(data: bytes) -> tuple[str, str]:
    """Read BIFF8 cell values from a legacy .xls Workbook stream."""

    streams = _ole_streams(data)
    blob = streams.get("Workbook") or streams.get("Book")
    if not blob:
        return "", "没有找到 Excel Workbook 流"

    records: list[tuple[int, bytes]] = []
    pos = 0
    while pos + 4 <= len(blob):
        record_id = int.from_bytes(blob[pos:pos + 2], "little")
        size = int.from_bytes(blob[pos + 2:pos + 4], "little")
        payload = blob[pos + 4:pos + 4 + size]
        if len(payload) < size:
            break
        records.append((record_id, payload))
        pos += 4 + size

    sheet_names: list[str] = []
    cells: dict[tuple[int, int, int], str] = {}
    shared: list[str] = []
    sheet = -1
    index = 0
    while index < len(records):
        record_id, record = records[index]
        if record_id == 0x0085:          # BOUNDSHEET
            name, _ = _biff_string(record, 6, length_bytes=1)
            sheet_names.append(name)
        elif record_id == 0x00FC:        # SST (+ CONTINUE)
            segments = [record]
            following = index + 1
            while following < len(records) and records[following][0] == 0x003C:
                segments.append(records[following][1])
                following += 1
            try:
                shared = _biff_sst(segments)
            except (IndexError, ValueError, OverflowError):
                shared = []
            index = following - 1
        elif record_id == 0x0809 and len(record) >= 4:  # BOF
            kind = int.from_bytes(record[2:4], "little")
            if kind == 0x0010:
                sheet += 1
            elif kind in (0x0005, 0x0006):
                sheet = -1
        elif record_id == 0x00FD and len(record) >= 10:  # LABELSST
            row = int.from_bytes(record[0:2], "little")
            col = int.from_bytes(record[2:4], "little")
            sst_index = int.from_bytes(record[6:10], "little")
            if 0 <= sst_index < len(shared):
                cells[(max(sheet, 0), row, col)] = shared[sst_index]
        elif record_id == 0x0204 and len(record) >= 8:   # LABEL
            row = int.from_bytes(record[0:2], "little")
            col = int.from_bytes(record[2:4], "little")
            value, _ = _biff_string(record, 6)
            cells[(max(sheet, 0), row, col)] = value
        elif record_id == 0x0203 and len(record) >= 14:  # NUMBER
            row = int.from_bytes(record[0:2], "little")
            col = int.from_bytes(record[2:4], "little")
            value = struct.unpack("<d", record[6:14])[0]
            cells[(max(sheet, 0), row, col)] = _biff_number(value)
        elif record_id == 0x027E and len(record) >= 10:  # RK
            row = int.from_bytes(record[0:2], "little")
            col = int.from_bytes(record[2:4], "little")
            value = _biff_rk(int.from_bytes(record[6:10], "little"))
            cells[(max(sheet, 0), row, col)] = _biff_number(value)
        elif record_id == 0x00BD and len(record) >= 8:   # MULRK
            row = int.from_bytes(record[0:2], "little")
            col = int.from_bytes(record[2:4], "little")
            cursor = 4
            while cursor + 6 <= len(record) - 2:
                value = _biff_rk(int.from_bytes(record[cursor + 2:cursor + 6], "little"))
                cells[(max(sheet, 0), row, col)] = _biff_number(value)
                cursor += 6
                col += 1
        elif record_id == 0x0006 and len(record) >= 14:  # FORMULA
            row = int.from_bytes(record[0:2], "little")
            col = int.from_bytes(record[2:4], "little")
            raw = record[6:14]
            if raw[6:8] == b"\xff\xff":
                if raw[0] == 0 and index + 1 < len(records) and records[index + 1][0] == 0x0207:
                    value, _ = _biff_string(records[index + 1][1], 0)
                    cells[(max(sheet, 0), row, col)] = value
                    index += 1
            else:
                cells[(max(sheet, 0), row, col)] = _biff_number(
                    struct.unpack("<d", raw)[0])
        index += 1

    if not cells:
        return "", "BIFF 表格里没有可提取的单元格"
    parts = ["【表格文本】"]
    for sheet_index in sorted({key[0] for key in cells}):
        name = (sheet_names[sheet_index] if sheet_index < len(sheet_names)
                else f"sheet{sheet_index + 1}")
        parts.append(f"— {name} —")
        rows = sorted({key[1] for key in cells if key[0] == sheet_index})
        cols = {key[2] for key in cells if key[0] == sheet_index}
        max_col = min(max(cols), 200)
        for row in rows[:5000]:
            values = [cells.get((sheet_index, row, col), "")
                      for col in range(max_col + 1)]
            if any(values):
                parts.append("\t".join(values).rstrip())
    text = "\n".join(parts)
    return text, "旧版 Excel BIFF 兼容解析（可能不完整）"


def _extract_ole_text(data: bytes, ext: str) -> tuple[str, str]:
    streams = _ole_streams(data)
    if not streams:
        return "", f"旧版 Office/OLE 文件结构无法读取（{ext or '未知'}）"
    preferred = {
        ".doc": ("WordDocument", "0Table", "1Table"),
        ".xls": ("Workbook", "Book"),
        ".ppt": ("PowerPoint Document", "Pictures"),
        ".msg": ("__substg1.0_1000001F", "__substg1.0_1010001F",
                 "__properties_version1.0"),
    }.get(ext, ())
    names = list(preferred) + [n for n in streams if n not in preferred]
    pieces: list[str] = []
    for name in names:
        blob = streams.get(name)
        if not blob:
            continue
        pieces.extend(_strings_from_ole(blob))
        if sum(len(p) for p in pieces) > 200_000:
            break
    text = "\n".join(pieces).strip()
    return text, ("旧版 Office/OLE 兼容解析（可能不完整）" if text
                  else "旧版 Office/OLE 文件里没有提取到可读文字")


def _extract_legacy_office(path: Path, data: bytes, ext: str) -> tuple[str, str]:
    """旧版 .doc/.xls/.ppt/.wps/.et/.dps 的转换链：LibreOffice → textutil → OLE 兜底。"""

    notes: list[str] = []
    text, note = _convert_with_soffice(path, ext, data)
    if text.strip():
        return text, note
    if note:
        notes.append(note)
    if ext in (".doc", ".wps"):
        text, note = _convert_with_textutil(path, data)
        if text.strip():
            return text, note
        if note:
            notes.append(note)
    if ext in (".xls", ".et"):
        text, note = _extract_xls_biff(data)
        if text.strip():
            return text, note
        if note:
            notes.append(note)
    text, note = _extract_ole_text(data, ext)
    if text.strip():
        return text, note
    return "", "；".join(x for x in (notes + [note]) if x)


_XML_TEXT = re.compile(r"<[^>]*?>\s*([^<]+?)\s*<", re.S)


def _xml_runs(xml: str, tag: str) -> list[str]:
    """All text runs of ``<tag ...>text</tag>`` in document order."""

    pattern = re.compile(rf"<{tag}\b[^>]*>(.*?)</{tag}>", re.S)
    out: list[str] = []
    for chunk in pattern.findall(xml):
        # A run may still contain nested inline markup; keep the text nodes.
        text = re.sub(r"<[^>]+>", "", chunk)
        text = html_lib.unescape(text)
        if text.strip():
            out.append(text)
    return out


def _extract_ooxml(path_name: str, data: bytes) -> tuple[str, str]:
    """Return (text, note) for a .docx/.xlsx/.pptx container."""

    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        return "", "不是有效的 Office 文档（zip 容器损坏）"

    ext = Path(path_name).suffix.lower()
    parts: list[str] = []

    try:
        if ext in {".docx", ".docm", ".dotx"}:
            names = ["word/document.xml"] + [
                n for n in zf.namelist()
                if re.match(r"word/(header|footer)\d*\.xml$", n)
            ]
            for name in names:
                if name not in zf.namelist():
                    continue
                xml = zf.read(name).decode("utf-8", "ignore")
                # Paragraph breaks first so runs don't run together.
                xml = xml.replace("</w:p>", "\n</w:p>")
                parts.extend(_xml_runs(xml, "w:t"))
        elif ext in {".pptx", ".pptm", ".potx"}:
            slides = sorted(
                (n for n in zf.namelist() if re.match(r"ppt/slides/slide\d+\.xml$", n)),
                key=lambda n: int(re.search(r"(\d+)", n).group(1)),
            )
            parts.append("【PPT 文本】")
            for name in slides:
                xml = zf.read(name).decode("utf-8", "ignore")
                runs = _xml_runs(xml, "a:t")
                if runs:
                    parts.append(f"— {Path(name).stem} —")
                    parts.append(" ".join(runs))
        else:  # .xlsx
            shared: list[str] = []
            if "xl/sharedStrings.xml" in zf.namelist():
                sx = zf.read("xl/sharedStrings.xml").decode("utf-8", "ignore")
                shared = _xml_runs(sx, "si")
            sheets = sorted(
                (n for n in zf.namelist() if re.match(r"xl/worksheets/sheet\d+\.xml$", n))
            )
            parts.append("【表格文本】")
            for name in sheets:
                xml = zf.read(name).decode("utf-8", "ignore")
                parts.append(f"— {Path(name).stem} —")
                for row in re.findall(r"<row\b.*?</row>", xml, re.S):
                    cells: list[str] = []
                    for cell in re.findall(r"<c\b.*?</c>|<c\b[^>]*/>", row, re.S):
                        inline = _xml_runs(cell, "t")
                        if inline:
                            cells.append(" ".join(inline))
                            continue
                        vs = _xml_runs(cell, "v")
                        if not vs:
                            continue
                        value = vs[0]
                        if re.search(r't="s"', cell):
                            try:
                                value = shared[int(value)]
                            except (ValueError, IndexError):
                                pass
                        cells.append(value)
                    if any(c.strip() for c in cells):
                        parts.append("\t".join(cells))
    except (KeyError, zipfile.BadZipFile, ValueError, IndexError) as exc:
        return "\n".join(parts), f"Office 文档解析部分失败：{type(exc).__name__}"

    text = "\n".join(p for p in parts if p and p.strip())
    return text.strip(), "" if text.strip() else "Office 文档里没有可提取的文字"


def _extract_ooxml_media_ocr(path_name: str, data: bytes, limit: int = 10) -> tuple[str, str]:
    """Office 文档正文为空时，OCR 内嵌图片（扫描版 Word/PPT 常见）。"""

    from . import ocr

    if not ocr.enabled():
        return "", ""
    ext = Path(path_name).suffix.lower()
    prefix = ("word/media/" if ext in {".docx", ".docm", ".dotx"}
              else "ppt/media/" if ext in {".pptx", ".pptm", ".potx"}
              else "xl/media/" if ext in {".xlsx", ".xlsm", ".xltx"} else "")
    zf = _zip_container(data)
    if not prefix or zf is None:
        return "", ""
    names = [n for n in zf.namelist()
             if n.startswith(prefix) and Path(n).suffix.lower() in IMAGE_EXTS]
    names.sort()
    texts: list[str] = []
    for name in names[:limit]:
        try:
            blob = zf.read(name)
        except (KeyError, zipfile.BadZipFile):
            continue
        if not ocr.supports(name, blob):
            continue
        result = ocr.ocr_bytes(Path(name).name, blob)
        if result.ok and result.text.strip():
            texts.append(result.text.strip())
    if not texts:
        return "", ""
    return "\n\n".join(texts), f"Office 内嵌图片 OCR（{len(texts)} 张）"


_PDF_STREAM = re.compile(rb"stream\r?\n(.*?)\r?\nendstream", re.S)
_PDF_TEXT_OP = re.compile(rb"\((?:\\.|[^\\()])*\)|<[0-9A-Fa-f\s]+>")


def _pdf_literal_to_text(literal: bytes) -> str:
    if literal.startswith(b"<"):
        hexes = re.sub(rb"[^0-9A-Fa-f]", b"", literal[1:-1])
        if len(hexes) % 2:
            hexes += b"0"
        try:
            return bytes.fromhex(hexes.decode("ascii")).decode("utf-16-be", "ignore")
        except (ValueError, UnicodeDecodeError):
            return ""
    body = literal[1:-1]
    out = bytearray()
    i = 0
    while i < len(body):
        ch = body[i]
        if ch == 0x5C and i + 1 < len(body):  # backslash escape
            nxt = body[i + 1 : i + 2]
            mapping = {b"n": b"\n", b"r": b"\r", b"t": b"\t", b"b": b"\b", b"f": b"\f"}
            if nxt in mapping:
                out += mapping[nxt]
                i += 2
                continue
            if nxt.isdigit():
                m = re.match(rb"[0-7]{1,3}", body[i + 1 : i + 4])
                if m:
                    out.append(int(m.group(0), 8) & 0xFF)
                    i += 1 + len(m.group(0))
                    continue
            out += nxt
            i += 2
            continue
        out.append(ch)
        i += 1
    return out.decode("latin-1", "ignore")


def _extract_pdf_naive(data: bytes) -> str:
    """Best-effort text recovery from a PDF's (Flate) content streams."""

    chunks: list[str] = []
    for raw in _PDF_STREAM.findall(data):
        blob = raw
        try:
            blob = zlib.decompress(raw)
        except zlib.error:
            try:
                blob = zlib.decompressobj().decompress(raw)
            except zlib.error:
                pass
        if b"Tj" not in blob and b"TJ" not in blob:
            continue
        line: list[str] = []
        for match in _PDF_TEXT_OP.finditer(blob):
            token = match.group(0)
            if token.startswith(b"("):
                line.append(_pdf_literal_to_text(token))
            else:
                line.append(_pdf_literal_to_text(token))
            if b"'" in blob[match.end() : match.end() + 2]:
                line.append("\n")
        text = "".join(line)
        if text.strip():
            chunks.append(text)
    joined = "\n".join(chunks)
    joined = re.sub(r"[ \t]{2,}", " ", joined)
    return joined.strip()


def _extract_pdf(path_name: str, data: bytes) -> tuple[str, str, int]:
    """返回 (文本, 解析器说明, 页数)。页数拿不到时为 0。"""

    pages = 0
    for module in ("pypdf", "PyPDF2"):
        try:
            mod = __import__(module)
        except ImportError:
            continue
        try:
            reader = mod.PdfReader(io.BytesIO(data))
            pages = len(reader.pages)
            text = "\n".join((page.extract_text() or "") for page in reader.pages)
            if text.strip():
                return text.strip(), f"由 {module} 提取", pages
        except Exception:  # noqa: BLE001 - any parser failure -> fallback
            pass
    try:
        from pdfminer.high_level import extract_text as _pm_extract

        text = _pm_extract(io.BytesIO(data))
        if text.strip():
            return text.strip(), "由 pdfminer 提取", pages
    except Exception:  # noqa: BLE001
        pass

    text = _extract_pdf_naive(data)
    if text.strip():
        quality = text_quality(text)
        if quality["readable"]:
            return text, "内置兜底解析（排版可能不完整；装 pypdf 可显著提升质量）", pages
        return "", (
            f"PDF 文字层无法正确解码（{quality['reason']}），疑似子集字体/CID 编码或扫描件："
            "建议装 pypdf 后重新入库（uv pip install --python .venv/bin/python pypdf），"
            "或改用文字版 / OCR 版 PDF"
        ), pages
    return "", "PDF 无文字层（可能是扫描件）；请提供文字版或已 OCR 的 PDF", pages


# 抽出文本「像不像正文」的两条判据。阈值来自真实样本实测：
#   正常报表 PDF：201 ~ 2656 字/页，最频繁 6 字片段占比 ≤ 0.15
#   扫描全能王生成的 PDF：43 页只有 428 字符（10 字/页），片段占比 0.86
PDF_MIN_CHARS_PER_PAGE = 50
PDF_MAX_REPEAT_SHARE = 0.5
PDF_MAX_REPEAT_DISTINCT = 60          # 重复判据只对「用字极单调」的文本生效


def text_plausibility(text: str, pages: int = 0) -> tuple[bool, str]:
    """抽出来的文本「像不像正文」——补 ``text_quality`` 看不见的那一环。

    ``text_quality`` 只看字符干不干净，看不出内容是不是正文。典型反例是扫描全能王
    导出的 PDF：文字层里只有一行水印「扫描全能王 创建」，字符完全干净、质检满分通过，
    于是被当成原文用，真正的报表内容一个字都没进来。这里加两条判据：

    * **每页字符数**（需要页数）：正文页总得有几百字；
    * **重复度**：最频繁的 6 字片段占全文比例，且全文字符种类极少
      （防止把「表格里大量重复的『无』」这类正常文档误判掉）。

    拿不到页数且文本不长时一律放行——判不准的时候不妄下结论。
    """

    text = text or ""
    if not text.strip():
        return True, ""

    if pages > 0:
        per_page = len(text) / pages
        if per_page < PDF_MIN_CHARS_PER_PAGE:
            return False, f"每页平均只有 {per_page:.0f} 个字符，而正文页通常数百字"

    stripped = re.sub(r"\s+", "", text)
    if len(stripped) >= 120 and len(set(stripped)) <= PDF_MAX_REPEAT_DISTINCT:
        counts = Counter(stripped[i:i + 6] for i in range(len(stripped) - 5))
        gram, count = counts.most_common(1)[0]
        share = count * 6 / len(stripped)
        if share > PDF_MAX_REPEAT_SHARE:
            return False, (f"高度重复：最频繁片段「{gram}」占 {share:.0%}，"
                           f"全篇仅 {len(set(stripped))} 种字符")
    return True, ""


def _read_document_raw(path: str | Path, data: bytes | None = None) -> DocText:
    """Read one file into plain text, never raising."""

    path = Path(path) if not isinstance(path, Path) else path
    name = path.name
    ext = path.suffix.lower()
    if data is None:
        try:
            data = path.read_bytes()
        except OSError as exc:
            return DocText(name=name, kind=ext.lstrip("."), ok=False,
                           note=f"无法读取文件：{exc}")

    kind = ext.lstrip(".") or "未知"
    try:
        if ext in TEXT_EXTS:
            return DocText(name=name, kind=kind, text=_decode(data).strip(), ok=True)
        if ext in DATA_EXTS:
            text = _decode(data).strip()
            return DocText(name=name, kind=kind, text=text, ok=bool(text),
                           note="" if text else "文件为空")
        if ext in HTML_EXTS:
            text = _strip_html(_decode(data))
            return DocText(name=name, kind="html", text=text, ok=bool(text))
        if ext in OOXML_EXTS:
            text, note = _extract_ooxml(name, data)
            if len(text.strip()) < 30:
                media_text, media_note = _extract_ooxml_media_ocr(name, data)
                if media_text:
                    text = (text + "\n\n" + media_text).strip()
                    note = "；".join(x for x in (note, media_note) if x)
            return DocText(name=name, kind=kind, text=text, ok=bool(text), note=note)
        if ext in PDF_EXTS:
            text, note, pages = _extract_pdf(name, data)
            return DocText(name=name, kind="pdf", text=text, ok=bool(text),
                           note=note, pages=pages)
        if ext in IMAGE_EXTS:
            return DocText(name=name, kind=kind, ok=False,
                           note="图片文件：使用 OCR 识别")
        if ext in RTF_EXTS:
            text = _rtf_to_text(data)
            return DocText(name=name, kind=kind, text=text, ok=bool(text),
                           note="" if text else "RTF 里没有可提取的文字")
        if ext in ODF_EXTS:
            text, note = _extract_odf(data, ext)
            return DocText(name=name, kind=kind, text=text, ok=bool(text), note=note)
        if ext == ".epub":
            text, note = _extract_epub(data)
            return DocText(name=name, kind=kind, text=text, ok=bool(text), note=note)
        if ext == ".ofd":
            text, note = _extract_ofd(data)
            return DocText(name=name, kind=kind, text=text, ok=bool(text), note=note)
        if ext in EMAIL_EXTS:
            text, note = _extract_email(data)
            return DocText(name=name, kind=kind, text=text, ok=bool(text), note=note)
        if ext in SQLITE_EXTS:
            text, note = _extract_sqlite(data)
            return DocText(name=name, kind=kind, text=text, ok=bool(text), note=note)
        if ext in APPLE_EXTS:
            text, note = _extract_iwork(data)
            return DocText(name=name, kind=kind, text=text, ok=bool(text), note=note)
        if ext in LEGACY_OFFICE_EXTS:
            text, note = _extract_legacy_office(path, data, ext)
            return DocText(name=name, kind=kind, text=text, ok=bool(text), note=note)
        if ext in OLE_EXTS:
            text, note = _extract_ole_text(data, ext)
            return DocText(name=name, kind=kind, text=text, ok=bool(text), note=note)
        # Unknown extension: try to read it as text anyway (many exports are
        # just .txt/.md with an unusual suffix).
        text = _decode(data).strip()
        sample = text[:2000]
        printable = sum(1 for c in sample if c.isprintable() or c in "\n\t ")
        textlike = sum(1 for c in sample
                       if c.isalnum() or c.isspace()
                       or unicodedata.category(c)[0] in {"P", "Z"})
        if (text and b"\x00" not in data[:4096]
                and printable >= len(sample) * 0.9
                and textlike >= len(sample) * 0.5):
            return DocText(name=name, kind=kind, text=text, ok=True,
                           note="未知扩展名，按纯文本处理")
        if data.startswith(_OLE_MAGIC):
            text, note = _extract_ole_text(data, ext)
            if text.strip():
                return DocText(name=name, kind=kind, text=text, ok=True, note=note)
        return DocText(name=name, kind=kind, ok=False,
                       note=f"不支持的格式（{ext or '无扩展名'}）")
    except Exception as exc:  # noqa: BLE001 - one bad file must not kill the run
        return DocText(name=name, kind=kind, ok=False,
                       note=f"解析失败：{type(exc).__name__}: {exc}")


def local_verdict(doc: DocText) -> tuple[bool, str]:
    """本地解析结果能不能直接用 → ``(可用?, 不可用时的原因)``。

    **判断只此一处**：生产链路（``read_document``）和诊断页面（GUI 的 OCR 测试页）
    都调它。之前诊断页自己抄了一遍判定，结果只查字符不查内容，水印件照样被判"可用"，
    和真实行为对不上——那种"两把尺子"的坑不能再踩。
    """

    if not doc.ok or not doc.text:
        return False, doc.note or "解析失败"
    quality = text_quality(doc.text)
    if not quality["readable"]:
        return False, f"解析质量过低（{quality['reason']}）"
    plausible, why = text_plausibility(doc.text, doc.pages)
    if not plausible:
        return False, f"文字层内容存疑（{why}）"
    return True, ""


def read_document(path: str | Path, data: bytes | None = None) -> DocText:
    """读一个文件 → 纯文本；**解析结果先过可读性门槛**。

    抽出来的文本如果是乱码（PDF 子集字体/CID 编码、扫描件、编码猜错），就标记为
    ``ok=False`` 并给出可操作的原因。这样乱码既不会进知识库被当成"原文引用"，
    也不会被塞给模型当上下文。文本本身仍挂在 ``text`` 上，便于排查。

    本地拿不到可用文字时，如果配了内网 OCR 服务（``COMPS_OCR_URL``），就把它
    当兜底再试一次（PaddleOCR-VL 网关或 Windows PP-StructureV3）；OCR 结果同样要过一遍
    ``text_quality``。服务没配或连不上时，
    行为与改造前完全一致。
    """

    doc = _read_document_raw(path, data)
    usable, reason = local_verdict(doc)
    if usable:
        return doc

    # 本地没拿下：解析失败、乱码，或文字层里只有水印（扫描全能王那类）。交给远程 OCR。
    fallback, suffix = _try_ocr(path, data)
    if fallback is not None:
        return fallback

    if not doc.ok or not doc.text:
        # 解析失败：原样保留抽取器给出的可操作说明（含"装 pypdf"那类建议）
        return DocText(name=doc.name, kind=doc.kind, text=doc.text, ok=doc.ok,
                       pages=doc.pages, note=(doc.note or "解析失败") + suffix)
    return DocText(
        name=doc.name, kind=doc.kind, text=doc.text, ok=False, pages=doc.pages,
        note=(f"{reason}，已跳过：疑似扫描件、只有水印的扫描 PDF，或文件编码不对。"
              "请改用文字版 / OCR 版，或 PDF 装上 pypdf 后重新入库"
              "（uv pip install --python .venv/bin/python pypdf）") + suffix,
    )


def _try_ocr(path: str | Path, data: bytes | None) -> tuple[DocText | None, str]:
    """本地解析没拿下时，把原始字节交给 Windows 上的 OCR 服务再试一次。

    返回 ``(可用的 DocText 或 None, 追加到 note 的说明)``。任何失败都只是说明文字，
    绝不让兜底本身把主流程带崩。
    """

    from . import ocr

    if not ocr.enabled():
        return None, ""

    name = Path(path).name
    raw = data
    if raw is None:
        try:
            raw = Path(path).read_bytes()
        except OSError as exc:
            return None, f"；OCR 兜底跳过（读取失败：{exc}）"
    if not ocr.supports(name, raw):
        return None, ""

    result = ocr.ocr_bytes(name, raw)
    if not result.ok:
        return None, f"；OCR 兜底不可用（{result.error}）"

    quality = text_quality(result.text)
    if not quality["readable"]:
        return None, f"；OCR 结果仍不合格（{quality['reason']}）"

    cost = "缓存命中" if result.cached else f"{result.elapsed:.1f}s"
    note = f"OCR 兜底（{result.engine or '远程 OCR'}，{result.pages} 页，{cost}）"
    return DocText(name=name, kind="ocr", text=result.text, ok=True, note=note), ""


def read_documents(paths: list[str | Path], log=None) -> list[DocText]:
    emit = log or (lambda _m: None)
    out: list[DocText] = []
    for path in paths:
        # 走工具注册表：上传材料属于 internal 级数据，调用必须留痕（审计日志）。
        from . import tools

        payload = tools.value("read_document", default=None, path=str(path))
        if isinstance(payload, dict):
            doc = DocText(
                name=str(payload.get("name") or Path(path).name),
                kind=str(payload.get("kind") or ""),
                text=str(payload.get("text") or ""),
                ok=bool(payload.get("ok")),
                note=str(payload.get("note") or ""),
                pages=int(payload.get("pages") or 0),
            )
        else:
            doc = DocText(name=Path(path).name, note="读取工具调用失败")
        out.append(doc)
        if doc.ok:
            emit(f"        {doc.name}：{doc.chars} 字符"
                 + (f"（{doc.note}）" if doc.note else ""))
        else:
            emit(f"        {doc.name}：读取失败 — {doc.note}")
    return out


def build_payload(docs: list[DocText],
                  per_file_chars: int = PER_FILE_CHARS,
                  total_chars: int = TOTAL_CHARS) -> str:
    """Render the readable files into one prompt block, with per-file headers."""

    parts: list[str] = []
    used = 0
    for doc in docs:
        if not doc.ok or not doc.text:
            continue
        budget = min(per_file_chars, max(0, total_chars - used))
        if budget <= 0:
            parts.append(f"### 文件：{doc.name}\n（已超出总长度上限，未纳入本次解读）")
            continue
        body = doc.text[:budget]
        if len(doc.text) > budget:
            body += "\n…（已截断）"
        used += len(body)
        parts.append(f"### 文件：{doc.name}\n{body}")
    return "\n\n".join(parts)


# --------------------------------------------------------------------------- #
# Model interpretation
# --------------------------------------------------------------------------- #


def offline_insight(docs: list[DocText], reason: str = "") -> DocumentInsight:
    """No-LLM fallback: keep file metadata + a raw excerpt so nothing is lost."""

    files = [d.meta() for d in docs]
    warnings: list[str] = []
    if reason:
        warnings.append(reason)
    readable = [d for d in docs if d.ok]
    if readable:
        warnings.append(
            "未配置服务器1 模型 API Key，材料只做了原文摘录、未做结构化解读；"
            "配置 key 后会自动抽取目标公司与同行业公司信息。"
        )
    return DocumentInsight(
        summary=(readable[0].text[:1200] if readable else ""),
        files=files,
        warnings=warnings,
    )


def interpret(docs: list[DocText], target_hint: str = "", sector: str = "",
              log=None) -> DocumentInsight:
    """Read the material with the model, falling back to a raw excerpt."""

    emit = log or (lambda _m: None)
    files = [d.meta() for d in docs]
    readable = [d for d in docs if d.ok and d.text.strip()]

    if not readable:
        insight = DocumentInsight(files=files)
        insight.warnings.append("提供的文件没有可读取的文字，材料解读已跳过。")
        return insight

    if not llm.available():
        insight = offline_insight(docs)
        insight.files = files
        return insight

    payload = build_payload(docs)
    try:
        data = llm.interpret_documents(payload, target_hint=target_hint, sector=sector) or {}
    except Exception as exc:  # noqa: BLE001
        emit(f"        材料解读失败：{type(exc).__name__}: {exc}")
        insight = offline_insight(docs, reason=f"材料解读失败：{type(exc).__name__}")
        insight.files = files
        return insight

    if not data:
        insight = offline_insight(docs, reason="模型未能返回结构化结果，已回退为原文摘录。")
        insight.files = files
        return insight

    companies = [c for c in (data.get("companies") or []) if isinstance(c, dict)]
    insight = DocumentInsight(
        target=dict(data.get("target") or {}),
        companies=companies,
        summary=str(data.get("summary") or ""),
        key_points=[str(p) for p in (data.get("key_points") or []) if str(p).strip()],
        files=files,
        warnings=[str(w) for w in (data.get("warnings") or []) if str(w).strip()],
    )
    return insight


def load(paths: list[str | Path], target_hint: str = "", sector: str = "",
         log=None) -> DocumentInsight:
    """Read + interpret a list of files in one call."""

    emit = log or (lambda _m: None)
    if not paths:
        return DocumentInsight()
    docs = read_documents(paths, log=emit)
    insight = interpret(docs, target_hint=target_hint, sector=sector, log=emit)
    return insight
