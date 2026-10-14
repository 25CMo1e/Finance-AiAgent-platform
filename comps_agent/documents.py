"""Collect and read the material a target company hands over.

In real engagements the target (or the deal team) sends a folder of material:
a company introduction deck, a business/financial summary, product one-pagers,
industry notes. Those files are often the *only* first-party description of a
private company, and they frequently mention competitors in the same industry.

This module turns a set of files into plain text so the model can read them
*before* the comps plan is fixed, and records which file each fact came from.
Extraction uses the standard library only:

* text / markdown / csv / json / html   -> decoded directly;
* ``.docx`` / ``.xlsx`` / ``.pptx``     -> the OOXML (zip) container is opened
  and the text runs are pulled out of the XML parts;
* ``.pdf``                              -> ``pypdf`` / ``PyPDF2`` / ``pdfminer``
  when one of them happens to be installed, otherwise a best-effort inflate +
  text-operator scan. Scanned / image-only PDFs yield nothing and are flagged
  so the report can say so instead of staying silent.
"""

from __future__ import annotations

import html as html_lib
import io
import re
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

TEXT_EXTS = {".txt", ".md", ".markdown", ".text", ".log", ".rst"}
DATA_EXTS = {".csv", ".tsv", ".json", ".jsonl", ".yaml", ".yml"}
HTML_EXTS = {".html", ".htm", ".xhtml"}
OOXML_EXTS = {".docx", ".xlsx", ".pptx"}
PDF_EXTS = {".pdf"}

SUPPORTED_EXTS = TEXT_EXTS | DATA_EXTS | HTML_EXTS | OOXML_EXTS | PDF_EXTS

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
        if ext == ".docx":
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
        elif ext == ".pptx":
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
            return DocText(name=name, kind=kind, text=text, ok=bool(text), note=note)
        if ext in PDF_EXTS:
            text, note, pages = _extract_pdf(name, data)
            return DocText(name=name, kind="pdf", text=text, ok=bool(text),
                           note=note, pages=pages)
        if ext == ".doc":
            return DocText(name=name, kind="doc", ok=False,
                           note="旧版 .doc 二进制格式不支持，请另存为 .docx 或 PDF")
        # Unknown extension: try to read it as text anyway (many exports are
        # just .txt/.md with an unusual suffix).
        text = _decode(data).strip()
        printable = sum(1 for c in text[:2000] if c.isprintable() or c in "\n\t ")
        if text and printable >= len(text[:2000]) * 0.9:
            return DocText(name=name, kind=kind, text=text, ok=True,
                           note="未知扩展名，按纯文本处理")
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

    本地拿不到可用文字时，如果配了 Windows 上的 OCR 服务（``COMPS_OCR_URL``），就把它
    当兜底再试一次；OCR 结果同样要过一遍 ``text_quality``。服务没配或连不上时，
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
            "未配置 DeepSeek API key，材料只做了原文摘录、未做结构化解读；"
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
