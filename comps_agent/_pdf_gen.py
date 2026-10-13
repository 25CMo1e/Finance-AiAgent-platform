"""PDF 生成器（由 export.py 以子进程方式调用，需要 reportlab 的 Python）。

用法：python _pdf_gen.py <payload.json>
payload.json = [[blocks...], out_path, title]

单独成文件的原因：它必须能被「带 reportlab 的运行时」直接执行，而不依赖本包
能否被那个解释器 import。
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from reportlab.platypus import Image as RLImage

# 可嵌入的中文字体（路径, 常规字重索引, 加粗字重索引）
# 关键：必须**嵌入**字体。CID 字体（STSong-Light）只写字体名、不带字形数据，
# 阅读器找不到替代字体时字宽会算错，表现为字距过窄/相邻字重叠。
_EMBED_FONTS = (
    ("/System/Library/Fonts/Supplemental/Songti.ttc", 6, 1),      # macOS: Songti SC Regular/Bold
    ("/System/Library/Fonts/Supplemental/Arial Unicode.ttf", 0, 0),
    ("/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc", 0, 0),
    ("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", 0, 0),
    ("/usr/share/fonts/truetype/arphic/uming.ttc", 0, 0),
)


def _register_fonts() -> tuple[str, bool, str]:
    """注册字体，优先可嵌入的 TTF/TTC；失败才退回 CID 字体。"""

    for path, regular_index, bold_index in _EMBED_FONTS:
        if not Path(path).exists():
            continue
        try:
            pdfmetrics.registerFont(TTFont("CJK", path, subfontIndex=regular_index))
            bold = "CJK"
            if bold_index != regular_index:
                try:
                    pdfmetrics.registerFont(TTFont("CJK-Bold", path, subfontIndex=bold_index))
                    bold = "CJK-Bold"
                except Exception:  # noqa: BLE001 - 没有粗体就用常规体
                    pass
            pdfmetrics.registerFontFamily(
                "CJK", normal="CJK", bold=bold, italic="CJK", boldItalic=bold
            )
            return "CJK", True, Path(path).name
        except Exception:  # noqa: BLE001 - 换下一个候选
            continue

    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    pdfmetrics.registerFontFamily(
        "STSong-Light", normal="STSong-Light", bold="STSong-Light",
        italic="STSong-Light", boldItalic="STSong-Light",
    )
    return "STSong-Light", False, "STSong-Light(未嵌入)"


FONT, FONT_EMBEDDED, FONT_SOURCE = _register_fonts()

H1 = ParagraphStyle("h1", fontName=FONT, fontSize=18, leading=26, spaceBefore=10, spaceAfter=6)
H2 = ParagraphStyle("h2", fontName=FONT, fontSize=14, leading=22, spaceBefore=12, spaceAfter=5)
H3 = ParagraphStyle("h3", fontName=FONT, fontSize=12, leading=19, spaceBefore=9, spaceAfter=4)
BODY = ParagraphStyle("body", fontName=FONT, fontSize=9.5, leading=15, spaceAfter=4)
BULLET = ParagraphStyle("bullet", parent=BODY, leftIndent=12, bulletIndent=2)
QUOTE = ParagraphStyle("quote", parent=BODY, leftIndent=12, textColor=colors.HexColor("#404040"))
CAPTION = ParagraphStyle("caption", fontName=FONT, fontSize=8.5, leading=13,
                         textColor=colors.HexColor("#5f6368"), spaceBefore=2, spaceAfter=8)

_BOLD = re.compile(r"\*\*(.+?)\*\*")


def rich(text: str) -> str:
    """转义 XML 并把 Markdown 的 **加粗** 变成 reportlab 的 <b> 标签。"""

    escaped = (text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return _BOLD.sub(r"<b>\1</b>", escaped)


def build(blocks: list[dict], out_path: str, title: str) -> None:
    doc = SimpleDocTemplate(
        str(out_path), pagesize=A4, title=title,
        leftMargin=18 * mm, rightMargin=18 * mm, topMargin=16 * mm, bottomMargin=16 * mm,
    )
    story: list = []
    for block in blocks:
        kind = block.get("kind")
        text = block.get("text") or ""
        if kind == "heading":
            level = block.get("level") or 1
            story.append(Paragraph(rich(text), H1 if level <= 1 else (H2 if level == 2 else H3)))
        elif kind == "bullet":
            story.append(Paragraph(rich(text), BULLET, bulletText="•"))
        elif kind == "quote":
            story.append(Paragraph(rich(text), QUOTE))
        elif kind == "table":
            rows = [[Paragraph(rich(str(c)), BODY) for c in row] for row in (block.get("rows") or [])]
            if not rows:
                continue
            table = Table(rows, repeatRows=1, hAlign="LEFT")
            table.setStyle(TableStyle([
                ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#9aa3b2")),
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f0f2f6")),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 4),
                ("RIGHTPADDING", (0, 0), (-1, -1), 4),
                ("TOPPADDING", (0, 0), (-1, -1), 3),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
            ]))
            story.append(Spacer(1, 4))
            story.append(table)
            story.append(Spacer(1, 6))
        elif kind == "image":
            png = block.get("png")
            if png and Path(png).exists():
                image = RLImage(str(png))
                avail = A4[0] - 36 * mm
                if image.imageWidth > avail:
                    ratio = avail / image.imageWidth
                    image.drawWidth = avail
                    image.drawHeight = image.imageHeight * ratio
                story.append(Spacer(1, 4))
                story.append(image)
                if (block.get("text") or "").strip():
                    story.append(Paragraph(rich(block["text"]), CAPTION))
                else:
                    story.append(Spacer(1, 6))
            else:
                story.append(Paragraph(
                    rich(f"【图表：{block.get('text') or ''}（未能转换，见同目录 charts/）】"), BODY))
        else:
            story.append(Paragraph(rich(text), BODY))
    doc.build(story)


def main() -> int:
    payload = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    blocks, out_path, title = payload
    build(blocks, out_path, title)
    print(f"ok font={FONT_SOURCE} embedded={FONT_EMBEDDED}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
