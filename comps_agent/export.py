"""报告导出：Markdown → Word(.docx) / PDF。

设计取舍（保持项目「零第三方依赖」的底线）：

- **.docx**：用标准库 ``zipfile`` 手写最小但合法的 OOXML，Word / WPS / Pages 都能打开；
- **.pdf**：借环境自带的 bundled Python（reportlab + 中文字体 STSong-Light），
  以子进程执行 ``_pdf_gen.py`` 生成；找不到该运行时会明确报错，绝不静默产出坏文件。

对外入口是 :func:`export`（工具 ``export_report`` 调用它）。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

SUPPORTED_FORMATS = {"docx": ".docx", "pdf": ".pdf"}


# --------------------------------------------------------------------------- #
# Markdown → 块结构
# --------------------------------------------------------------------------- #


@dataclass
class Block:
    kind: str  # heading / paragraph / bullet / quote / table / image
    text: str = ""
    level: int = 0
    rows: list[list[str]] = field(default_factory=list)
    src: str = ""   # 图片块的原始路径（Markdown 里的相对路径）
    png: str = ""   # 转换后的 PNG 路径（导出时填充）


_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*$")
_BULLET = re.compile(r"^\s*[-*+]\s+(.*)$")
_QUOTE = re.compile(r"^\s*>\s?(.*)$")
_IMAGE = re.compile(r"!\[([^\]]*)\]\(([^)]+)\)")
_LINK = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")
_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)*\|?\s*$")
_RULE = re.compile(r"^\s*(?:-{3,}|\*{3,}|_{3,})\s*$")
_INLINE = re.compile(r"\*\*(.+?)\*\*|`([^`]+)`")
_IMAGE_ONLY = re.compile(r"^\s*!\[([^\]]*)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)\s*$")


def _plain(text: str) -> str:
    text = _IMAGE.sub(lambda m: f"【图表：{m.group(1) or Path(m.group(2)).name}】", text)
    text = _LINK.sub(r"\1", text)
    return text.replace("`", "").strip()


def _cells(line: str) -> list[str]:
    line = line.strip()
    if line.startswith("|"):
        line = line[1:]
    if line.endswith("|"):
        line = line[:-1]
    return [_plain(c) for c in line.split("|")]


def parse_markdown(markdown_text: str) -> list[Block]:
    """把报告 Markdown 拆成标题 / 段落 / 项目符号 / 引用 / 表格块。"""

    lines = (markdown_text or "").replace("\r\n", "\n").split("\n")
    blocks: list[Block] = []
    para: list[str] = []

    def flush() -> None:
        if para:
            joined = " ".join(x.strip() for x in para if x.strip())
            if joined:
                blocks.append(Block("paragraph", text=_plain(joined)))
            para.clear()

    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if not stripped:
            flush()
            i += 1
            continue

        heading = _HEADING.match(line)
        if heading:
            flush()
            blocks.append(Block("heading", text=_plain(heading.group(2)),
                                level=len(heading.group(1))))
            i += 1
            continue

        if "|" in line and i + 1 < len(lines) and _TABLE_SEP.match(lines[i + 1]) and "|" in lines[i + 1]:
            flush()
            rows = [_cells(line)]
            j = i + 2
            while j < len(lines) and "|" in lines[j] and lines[j].strip():
                rows.append(_cells(lines[j]))
                j += 1
            blocks.append(Block("table", rows=rows))
            i = j
            continue

        bullet = _BULLET.match(line)
        if bullet:
            flush()
            blocks.append(Block("bullet", text=_plain(bullet.group(1))))
            i += 1
            continue

        if _QUOTE.match(line):
            flush()
            quote: list[str] = []
            while i < len(lines) and _QUOTE.match(lines[i]):
                quote.append(_QUOTE.match(lines[i]).group(1).strip())
                i += 1
            blocks.append(Block("quote", text=_plain(" ".join(quote))))
            continue

        if _RULE.match(line):
            flush()
            i += 1
            continue

        # 独占一行的图片 → 图片块（导出时转 PNG 嵌进 Word/PDF）
        image_only = _IMAGE_ONLY.match(line)
        if image_only:
            flush()
            blocks.append(Block("image", text=image_only.group(1) or "",
                                src=image_only.group(2)))
            i += 1
            continue

        para.append(line)
        i += 1

    flush()
    return blocks


# --------------------------------------------------------------------------- #
# Word（.docx）—— 纯标准库
# --------------------------------------------------------------------------- #

_HEAD = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
_W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'

_CONTENT_TYPES = _HEAD + """
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Default Extension="png" ContentType="image/png"/>
  <Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
  <Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>
  <Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>
  <Override PartName="/docProps/app.xml" ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/>
</Types>"""

_RELS = _HEAD + """
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
  <Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>
  <Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/extended-properties" Target="docProps/app.xml"/>
</Relationships>"""

_DOC_RELS = _HEAD + """
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>
</Relationships>"""

# 图片用：A4 正文宽度（twips）= 11906 - 1080*2 = 9746，换算成 EMU
_CONTENT_WIDTH_EMU = int(9746 / 1440 * 914400)


def _png_size(path: str) -> tuple[int, int]:
    """从 PNG 头读尺寸（标准库即可）。"""

    import struct

    try:
        with open(path, "rb") as fh:
            head = fh.read(24)
    except OSError:
        return 0, 0
    if len(head) < 24 or head[:8] != b"\x89PNG\r\n\x1a\n":
        return 0, 0
    return struct.unpack(">II", head[16:24])


def _image_paragraph(rid: str, index: int, cx: int, cy: int, name: str) -> str:
    """Word 内联图片（w:drawing）。"""

    return (
        "<w:p><w:r><w:drawing>"
        f'<wp:inline distT="0" distB="0" distL="0" distR="0">'
        f'<wp:extent cx="{cx}" cy="{cy}"/><wp:docPr id="{index}" name="Picture {index}"/>'
        '<wp:cNvGraphicFramePr><a:graphicFrameLocks xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" noChangeAspect="1"/></wp:cNvGraphicFramePr>'
        '<a:graphic xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
        '<a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture">'
        '<pic:pic xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture">'
        f'<pic:nvPicPr><pic:cNvPr id="{index}" name="{_esc(name)}"/><pic:cNvPicPr/></pic:nvPicPr>'
        f'<pic:blipFill><a:blip r:embed="{rid}"/><a:stretch><a:fillRect/></a:stretch></pic:blipFill>'
        f'<pic:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="{cx}" cy="{cy}"/></a:xfrm>'
        '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></pic:spPr>'
        "</pic:pic></a:graphicData></a:graphic></wp:inline></w:drawing></w:r></w:p>"
    )

_STYLES = _HEAD + f"""
<w:styles {_W}>
  <w:docDefaults><w:rPrDefault><w:rPr>
    <w:rFonts w:ascii="Calibri" w:eastAsia="宋体" w:hAnsi="Calibri"/>
    <w:sz w:val="21"/><w:szCs w:val="21"/>
  </w:rPr></w:rPrDefault></w:docDefaults>
  <w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/><w:qFormat/></w:style>
  <w:style w:type="paragraph" w:styleId="Heading1">
    <w:name w:val="heading 1"/><w:basedOn w:val="Normal"/><w:qFormat/>
    <w:pPr><w:spacing w:before="240" w:after="120"/><w:outlineLvl w:val="0"/></w:pPr>
    <w:rPr><w:b/><w:sz w:val="32"/><w:szCs w:val="32"/></w:rPr>
  </w:style>
  <w:style w:type="paragraph" w:styleId="Heading2">
    <w:name w:val="heading 2"/><w:basedOn w:val="Normal"/><w:qFormat/>
    <w:pPr><w:spacing w:before="220" w:after="100"/><w:outlineLvl w:val="1"/></w:pPr>
    <w:rPr><w:b/><w:sz w:val="26"/><w:szCs w:val="26"/></w:rPr>
  </w:style>
  <w:style w:type="paragraph" w:styleId="Heading3">
    <w:name w:val="heading 3"/><w:basedOn w:val="Normal"/><w:qFormat/>
    <w:pPr><w:spacing w:before="180" w:after="80"/><w:outlineLvl w:val="2"/></w:pPr>
    <w:rPr><w:b/><w:sz w:val="23"/><w:szCs w:val="23"/></w:rPr>
  </w:style>
  <w:style w:type="paragraph" w:styleId="Quote">
    <w:name w:val="Quote"/><w:basedOn w:val="Normal"/>
    <w:pPr><w:ind w:left="360"/><w:pBdr><w:left w:val="single" w:sz="12" w:space="8" w:color="2F4FD8"/></w:pBdr></w:pPr>
    <w:rPr><w:i/><w:color w:val="404040"/></w:rPr>
  </w:style>
  <w:style w:type="paragraph" w:styleId="ListParagraph">
    <w:name w:val="List Paragraph"/><w:basedOn w:val="Normal"/>
    <w:pPr><w:ind w:left="420"/></w:pPr>
  </w:style>
  <w:style w:type="table" w:styleId="TableGrid">
    <w:name w:val="Table Grid"/><w:tblPr><w:tblBorders>
      <w:top w:val="single" w:sz="4" w:color="808080"/>
      <w:left w:val="single" w:sz="4" w:color="808080"/>
      <w:bottom w:val="single" w:sz="4" w:color="808080"/>
      <w:right w:val="single" w:sz="4" w:color="808080"/>
      <w:insideH w:val="single" w:sz="4" w:color="808080"/>
      <w:insideV w:val="single" w:sz="4" w:color="808080"/>
    </w:tblBorders></w:tblPr>
  </w:style>
</w:styles>"""


def _esc(text: str) -> str:
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _runs(text: str) -> str:
    """段落内联：**加粗** 与 ``等宽``。"""

    out: list[str] = []
    pos = 0
    for match in _INLINE.finditer(text):
        if match.start() > pos:
            out.append(f'<w:r><w:t xml:space="preserve">{_esc(text[pos:match.start()])}</w:t></w:r>')
        if match.group(1) is not None:
            out.append('<w:r><w:rPr><w:b/></w:rPr>'
                       f'<w:t xml:space="preserve">{_esc(match.group(1))}</w:t></w:r>')
        else:
            out.append('<w:r><w:rPr><w:rFonts w:ascii="Consolas" w:hAnsi="Consolas"/></w:rPr>'
                       f'<w:t xml:space="preserve">{_esc(match.group(2))}</w:t></w:r>')
        pos = match.end()
    if pos < len(text):
        out.append(f'<w:r><w:t xml:space="preserve">{_esc(text[pos:])}</w:t></w:r>')
    return "".join(out) or "<w:r><w:t/></w:r>"


def _paragraph(text: str, style: str = "") -> str:
    ppr = f'<w:pPr><w:pStyle w:val="{style}"/></w:pPr>' if style else ""
    return f"<w:p>{ppr}{_runs(text)}</w:p>"


def _table(rows: list[list[str]]) -> str:
    if not rows:
        return ""
    width = max(len(r) for r in rows)
    grid = "".join('<w:gridCol w:w="2000"/>' for _ in range(width))
    body: list[str] = []
    for index, row in enumerate(rows):
        cells: list[str] = []
        for col in range(width):
            value = row[col] if col < len(row) else ""
            if index == 0:
                runs = f'<w:r><w:rPr><w:b/></w:rPr><w:t xml:space="preserve">{_esc(value)}</w:t></w:r>'
            else:
                runs = _runs(value)
            cells.append(
                '<w:tc><w:tcPr><w:tcW w:w="2000" w:type="dxa"/></w:tcPr>'
                f"<w:p>{runs}</w:p></w:tc>"
            )
        body.append(f"<w:tr>{''.join(cells)}</w:tr>")
    return (
        '<w:tbl><w:tblPr><w:tblStyle w:val="TableGrid"/>'
        '<w:tblW w:w="0" w:type="auto"/></w:tblPr>'
        f"<w:tblGrid>{grid}</w:tblGrid>{''.join(body)}</w:tbl>"
        + _paragraph("")
    )


def _body(blocks: list[Block], image_rids: dict[int, str] | None = None) -> str:
    parts: list[str] = []
    image_rids = image_rids or {}
    for index, block in enumerate(blocks):
        if block.kind == "heading":
            parts.append(_paragraph(block.text, f"Heading{min(max(block.level, 1), 3)}"))
        elif block.kind == "bullet":
            parts.append(_paragraph("• " + block.text, "ListParagraph"))
        elif block.kind == "quote":
            parts.append(_paragraph(block.text, "Quote"))
        elif block.kind == "table":
            parts.append(_table(block.rows))
        elif block.kind == "image":
            rid = image_rids.get(index)
            if rid and block.png:
                width_px, height_px = _png_size(block.png)
                if width_px and height_px:
                    cx = _CONTENT_WIDTH_EMU
                    cy = int(cx * height_px / width_px)
                    parts.append(_image_paragraph(rid, index, cx, cy, Path(block.png).name))
                    if block.text:
                        parts.append(_paragraph(f"图：{block.text}", "ListParagraph"))
                    continue
            parts.append(_paragraph(f"【图表：{block.text or block.src}（未能转换，见同目录 charts/）】"))
        else:
            parts.append(_paragraph(block.text))
    return "".join(parts)


def write_docx(blocks: list[Block], out_path: Path, title: str = "") -> Path:
    """把块结构写成最小但合法的 .docx（标准库实现，零依赖）。"""

    out_path = Path(out_path).expanduser()
    out_path.parent.mkdir(parents=True, exist_ok=True)

    # 图片块 → word/media/imageN.png + 关系 id（从 rId100 起，避开样式表 rId1）
    image_rids: dict[int, str] = {}
    media: list[tuple[str, bytes]] = []
    for index, block in enumerate(blocks):
        if block.kind != "image" or not block.png or not Path(block.png).exists():
            continue
        name = f"image{len(media) + 1}.png"
        media.append((name, Path(block.png).read_bytes()))
        image_rids[index] = f"rId{100 + len(media)}"

    document = (
        _HEAD + f'<w:document {_W} xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
        ' xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"><w:body>'
        + _body(blocks, image_rids)
        + '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/>'
          '<w:pgMar w:top="1440" w:right="1080" w:bottom="1440" w:left="1080"/></w:sectPr>'
        + "</w:body></w:document>"
    )
    core = (
        _HEAD + '<cp:coreProperties '
        'xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/">'
        f"<dc:title>{_esc(title or out_path.stem)}</dc:title>"
        "<dc:creator>AI 平台 Demo</dc:creator></cp:coreProperties>"
    )
    app = (
        _HEAD + '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties">'
        "<Application>AI 平台 Demo</Application></Properties>"
    )
    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", _CONTENT_TYPES)
        zf.writestr("_rels/.rels", _RELS)
        zf.writestr("word/document.xml", document)
        zf.writestr("word/styles.xml", _STYLES)
        rels = _DOC_RELS.replace(
            "</Relationships>",
            "".join(
                '<Relationship Id="rId%d" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" '
                'Target="media/%s"/>' % (100 + i, name)
                for i, (name, _) in enumerate(media, start=1)
            ) + "</Relationships>",
        )
        zf.writestr("word/_rels/document.xml.rels", rels)
        for name, data in media:
            zf.writestr(f"word/media/{name}", data)
        zf.writestr("docProps/core.xml", core)
        zf.writestr("docProps/app.xml", app)
    return out_path


# --------------------------------------------------------------------------- #
# PDF —— 借 bundled Python（reportlab + 中文字体）
# --------------------------------------------------------------------------- #

_PDF_GEN = Path(__file__).resolve().parent / "_pdf_gen.py"
_SVG_RENDER = Path(__file__).resolve().parent / "_svg_render.py"
_pdf_python_cache: Optional[str] = None
_render_python_cache: Optional[str] = None
_png_cache: dict[str, Optional[str]] = {}


def find_office_python() -> Optional[str]:
    """找一个能 import reportlab 的 Python（优先环境自带的 bundled 运行时）。"""

    global _pdf_python_cache
    if _pdf_python_cache:
        return _pdf_python_cache

    candidates: list[str] = []
    if os.environ.get("AI_PLATFORM_PDF_PYTHON"):
        candidates.append(os.environ["AI_PLATFORM_PDF_PYTHON"])
    home = Path.home()
    candidates += [str(p) for p in sorted(home.glob(".cache/codex-runtimes/*/dependencies/python/bin/python3"))]
    candidates += [sys.executable, shutil.which("python3") or ""]

    for candidate in candidates:
        if not candidate or not Path(candidate).exists():
            continue
        try:
            probe = subprocess.run([candidate, "-c", "import reportlab"],
                                   capture_output=True, timeout=25, check=False)
        except (OSError, subprocess.SubprocessError):
            continue
        if probe.returncode == 0:
            _pdf_python_cache = candidate
            return candidate
    return None


def write_pdf(blocks: list[Block], out_path: Path, title: str = "") -> dict:
    """用 bundled Python + reportlab 生成 PDF（含中文）。"""

    python = find_office_python()
    if python is None:
        raise RuntimeError(
            "未找到可用的 PDF 运行时（需要带 reportlab 的 Python）。"
            "可设置环境变量 AI_PLATFORM_PDF_PYTHON，或改用 docx 导出。"
        )
    out_path = Path(out_path).expanduser()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    payload = [
        {"kind": b.kind, "text": b.text, "level": b.level, "rows": b.rows, "png": b.png}
        for b in blocks
    ]
    with tempfile.TemporaryDirectory() as tmp:
        data_path = Path(tmp) / "blocks.json"
        data_path.write_text(
            json.dumps([payload, str(out_path), title or out_path.stem], ensure_ascii=False),
            encoding="utf-8",
        )
        proc = subprocess.run([python, str(_PDF_GEN), str(data_path)],
                              capture_output=True, text=True, timeout=180, check=False)
    if proc.returncode != 0 or not out_path.exists():
        raise RuntimeError(f"PDF 生成失败：{(proc.stderr or '').strip()[:300]}")
    # 生成器会回报用了哪个字体、是否嵌入（未嵌入时字距可能被阅读器算错）
    font, embedded = "", False
    for token in (proc.stdout or "").split():
        if token.startswith("font="):
            font = token[5:]
        elif token.startswith("embedded="):
            embedded = token[9:].lower() == "true"
    return {"path": out_path, "font": font, "font_embedded": embedded}


# --------------------------------------------------------------------------- #
# 对外入口
# --------------------------------------------------------------------------- #


def find_pil_python() -> Optional[str]:
    """找一个带 Pillow 的 Python（用于把图表 SVG 渲染成 PNG）。"""

    global _render_python_cache
    if _render_python_cache:
        return _render_python_cache
    candidates: list[str] = []
    if os.environ.get("AI_PLATFORM_PDF_PYTHON"):
        candidates.append(os.environ["AI_PLATFORM_PDF_PYTHON"])
    candidates += [str(p) for p in sorted(
        Path.home().glob(".cache/codex-runtimes/*/dependencies/python/bin/python3"))]
    candidates += [sys.executable, shutil.which("python3") or ""]
    for candidate in candidates:
        if not candidate or not Path(candidate).exists():
            continue
        try:
            probe = subprocess.run([candidate, "-c", "import PIL"],
                                   capture_output=True, timeout=25, check=False)
        except (OSError, subprocess.SubprocessError):
            continue
        if probe.returncode == 0:
            _render_python_cache = candidate
            return candidate
    return None


def svg_to_png(svg_path: Path, out_dir: Path, scale: int = 2) -> Optional[Path]:
    """把图表 SVG 渲染成 PNG；失败返回 None（调用方保留占位文字）。"""

    key = str(svg_path)
    if key in _png_cache:
        cached = _png_cache[key]
        return Path(cached) if cached else None
    python = find_pil_python()
    if python is None:
        _png_cache[key] = None
        return None
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / (Path(svg_path).stem + ".png")
    try:
        proc = subprocess.run([python, str(_SVG_RENDER), str(svg_path), str(out), str(scale)],
                              capture_output=True, text=True, timeout=120, check=False)
    except (OSError, subprocess.SubprocessError):
        _png_cache[key] = None
        return None
    ok = proc.returncode == 0 and out.exists()
    _png_cache[key] = str(out) if ok else None
    return out if ok else None


def _attach_images(blocks: list[Block], base_dir: Path, out_dir: Path) -> int:
    """把图片块解析成可嵌入的 PNG（图表 SVG 先渲染）。返回成功数。"""

    attached = 0
    for block in blocks:
        if block.kind != "image" or not block.src:
            continue
        src = Path(block.src)
        if not src.is_absolute():
            src = base_dir / block.src
        if not src.exists():
            continue
        if src.suffix.lower() == ".png":
            block.png = str(src)
            attached += 1
        else:
            png = svg_to_png(src, out_dir)
            if png is not None:
                block.png = str(png)
                attached += 1
    return attached


def export(markdown_text: str, out_path: Path, fmt: str = "docx", title: str = "",
           base_dir: Optional[Path] = None, embed_images: bool = True) -> dict:
    """把报告 Markdown 导出成 Word 或 PDF，返回 {path, format, blocks, bytes, images}。"""

    fmt = (fmt or "docx").lower().lstrip(".")
    if fmt not in SUPPORTED_FORMATS:
        raise ValueError(f"不支持的导出格式：{fmt}（可选：{', '.join(SUPPORTED_FORMATS)}）")
    out_path = Path(out_path).expanduser()
    if out_path.suffix.lower() != SUPPORTED_FORMATS[fmt]:
        out_path = out_path.with_suffix(SUPPORTED_FORMATS[fmt])
    blocks = parse_markdown(markdown_text or "")
    images = 0
    if embed_images:
        # 图片路径按报告所在目录解析（如 charts/valuation.svg）
        images = _attach_images(blocks, Path(base_dir or out_path.parent),
                                out_path.parent / "media")
    if fmt == "docx":
        write_docx(blocks, out_path, title=title)
        font_info: dict = {}
    else:
        font_info = write_pdf(blocks, out_path, title=title)
    return {"path": str(out_path), "format": fmt, "blocks": len(blocks), "images": images,
            "bytes": out_path.stat().st_size,
            "font": font_info.get("font", ""),
            "font_embedded": font_info.get("font_embedded")}
