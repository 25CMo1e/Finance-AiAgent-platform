"""版式还原：把 PDF / OCR 结构化结果变成「版面模型」，供 Word 导出复用。

两条来源，保真度差别很大，页面上会明确标注用的哪一条：

1. **数字版 PDF（pdfminer 逐字坐标）**：能拿到每行的 x/y、字号、粗体、表格边框线，
   所以页边距、居中标题、缩进、表格位置都能还原到接近原样。
2. **扫描件 / 图片（内网 OCR 返回的结构化 Markdown）**：只有结构（标题 / 表格 / 列表），
   没有坐标，按结构还原 —— 层级和内容对得上，行位置不会逐行对齐。

模型（:class:`LayoutDoc`）与导出解耦：:mod:`comps_agent.desens` 负责写成 .docx，
:func:`preview_html` 用同一份模型渲染预览，保证「预览看到的 = Word 里的」。

只依赖标准库；pdfminer.six 装了就走上坐标的高保真路径，没装则明确降级。
"""

from __future__ import annotations

import base64
import html as html_lib
import io
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Iterator, Optional

# A4 + 常见页边距（pt）。没有坐标可依据时（OCR 路径）用它兜底。
A4_W, A4_H = 595.32, 841.92
DEFAULT_MARGIN = 72.0

_BOLD_TOKENS = ("bold", "black", "heavy", "semibold", "demibold")
_ITALIC_TOKENS = ("italic", "oblique")
_CJK = re.compile(r"[\u3000-\u303f\u4e00-\u9fff\uff00-\uffef]")

# PDF 里没有 ToUnicode 映射的字形，pdfminer 会写成 ``(cid:NNN)``。这里只还原最确定的
# 那一个（项目符号），并在导出说明里讲清楚；其余 ``(cid:NNN)`` 一律保持原样，不做猜测。
_CID_FIXES = {"(cid:127)": "•"}


def _fix_unmapped(text: str) -> tuple[str, int]:
    hits = 0
    for token, char in _CID_FIXES.items():
        count = text.count(token)
        if count:
            text = text.replace(token, char)
            hits += count
    return text, hits


# 表格的最小可信规模：一行一列（往往只是页面边框或背景块）不算表格。
MIN_TABLE_ROWS = 2
MIN_TABLE_COLS = 1
MIN_TABLE_LINES = 3


class LayoutUnavailable(Exception):
    """这份文件走不了「按坐标还原」的路径（缺依赖 / 没有文字层 / 解析失败）。"""


# --------------------------------------------------------------------------- #
# 模型
# --------------------------------------------------------------------------- #


@dataclass
class ParaLine:
    """一行文字的绝对位置（pt，页面左上角为原点）。绝对定位模式逐行用它。"""

    text: str
    x: float
    y: float          # 行顶
    width: float
    size: float
    bold: bool = False
    italic: bool = False


@dataclass
class Para:
    kind: str = "paragraph"          # paragraph / heading
    text: str = ""
    level: int = 0                   # heading 层级（1 起）
    size: float = 10.5               # pt
    bold: bool = False
    italic: bool = False
    align: str = "left"              # left / center / right / justify
    indent_left: float = 0.0         # pt，相对版心左边
    space_before: float = 0.0        # pt
    leading: float = 0.0             # pt，行间距（0 = 用字号推算）
    x: float = 0.0                   # 绝对位置（左上角）
    y: float = 0.0
    lines: list[ParaLine] = field(default_factory=list)
    # 脱敏后的分段：[(文本, 是否被脱敏)]；为空表示整段都没命中。
    runs: list[tuple[str, bool]] = field(default_factory=list)


@dataclass
class Table:
    rows: list[list[str]] = field(default_factory=list)
    widths: list[float] = field(default_factory=list)     # pt，每列宽度
    header: bool = False                                  # 首行是否表头
    size: float = 9.5
    x: float = 0.0
    y: float = 0.0
    indent_left: float = 0.0


@dataclass
class Image:
    data: bytes = b""
    ext: str = "png"                 # png / jpg
    width: float = 0.0               # pt
    height: float = 0.0
    x: float = 0.0
    y: float = 0.0
    note: str = ""


@dataclass
class Page:
    width: float = A4_W
    height: float = A4_H
    margin_top: float = DEFAULT_MARGIN
    margin_bottom: float = DEFAULT_MARGIN
    margin_left: float = DEFAULT_MARGIN
    margin_right: float = DEFAULT_MARGIN
    items: list[Any] = field(default_factory=list)        # Para / Table / Image


@dataclass
class LayoutDoc:
    pages: list[Page] = field(default_factory=list)
    engine: str = ""                 # pdf-layout / ocr-markdown / text
    source_name: str = ""
    notes: list[str] = field(default_factory=list)

    @property
    def stats(self) -> dict:
        paras = headings = tables = images = chars = 0
        for page in self.pages:
            for item in page.items:
                if isinstance(item, Para):
                    paras += 1
                    chars += len(item.text)
                    if item.kind == "heading":
                        headings += 1
                elif isinstance(item, Table):
                    tables += 1
                    chars += sum(len(c) for row in item.rows for c in row)
                elif isinstance(item, Image):
                    images += 1
        return {"pages": len(self.pages), "paragraphs": paras, "headings": headings,
                "tables": tables, "images": images, "chars": chars}

    def plain_text(self) -> str:
        out: list[str] = []
        for page in self.pages:
            for item in page.items:
                if isinstance(item, Para):
                    out.append(item.text)
                elif isinstance(item, Table):
                    out.extend("\t".join(row) for row in item.rows)
        return "\n".join(out)


# --------------------------------------------------------------------------- #
# pdfminer：逐行坐标
# --------------------------------------------------------------------------- #


class _PdfMiner:
    """pdfminer.six 的按需导入（缺依赖时给出可操作的原因）。"""

    def __init__(self) -> None:
        try:
            from pdfminer.high_level import extract_pages
            from pdfminer.layout import (LAParams, LTChar, LTCurve, LTFigure,
                                         LTImage, LTLine, LTTextContainer,
                                         LTTextLine)
        except ImportError as exc:  # pragma: no cover - 取决于环境
            raise LayoutUnavailable(
                "未安装 pdfminer.six，装它才能按坐标还原 PDF 版式："
                "uv pip install --python .venv/bin/python pdfminer.six") from exc
        self.extract_pages = extract_pages
        self.LAParams = LAParams
        self.LTChar = LTChar
        self.LTCurve = LTCurve
        self.LTFigure = LTFigure
        self.LTImage = LTImage
        self.LTLine = LTLine
        self.LTTextContainer = LTTextContainer
        self.LTTextLine = LTTextLine


def pdfminer_available() -> bool:
    try:
        _PdfMiner()
        return True
    except LayoutUnavailable:
        return False


@dataclass
class _RawLine:
    text: str
    x0: float
    x1: float
    top: float          # 行顶（页面左上角为原点）
    bottom: float
    size: float
    bold: bool
    italic: bool

    @property
    def height(self) -> float:
        return max(1.0, self.bottom - self.top)


def _walk(obj: Any, pm: _PdfMiner, kinds: tuple) -> Iterator[Any]:
    """深度遍历 pdfminer 版面树（文字和图元都可能嵌在 LTFigure 里）。"""

    if isinstance(obj, pm.LTTextLine):
        if isinstance(obj, kinds):
            yield obj
        return
    if isinstance(obj, kinds):
        yield obj
    if isinstance(obj, (pm.LTTextContainer, pm.LTFigure)) or hasattr(obj, "__iter__"):
        try:
            children = list(obj)
        except TypeError:
            return
        for child in children:
            yield from _walk(child, pm, kinds)


def _lines_of_page(page: Any, pm: _PdfMiner, page_h: float,
                   fixes: Optional[list[int]] = None) -> list[_RawLine]:
    out: list[_RawLine] = []
    for obj in _walk(page, pm, (pm.LTTextLine,)):
        raw_text = obj.get_text()
        if not raw_text or not raw_text.strip():
            continue
        text, hits = _fix_unmapped(raw_text)
        if hits and fixes is not None:
            fixes[0] += hits
        chars = [c for c in obj if isinstance(c, pm.LTChar)]
        if not chars:
            continue
        names = [str(c.fontname or "").lower() for c in chars]
        size = Counter(round(float(c.size), 1) for c in chars).most_common(1)[0][0]
        x0, y0, x1, y1 = obj.bbox
        out.append(_RawLine(
            text=text.strip(), x0=float(x0), x1=float(x1),
            top=float(page_h - y1), bottom=float(page_h - y0), size=float(size),
            bold=any(any(t in n for t in _BOLD_TOKENS) for n in names),
            italic=any(any(t in n for t in _ITALIC_TOKENS) for n in names),
        ))
    return out


def _segments_of_page(page: Any, pm: _PdfMiner
                      ) -> tuple[list[tuple[float, float, float]],
                                 list[tuple[float, float, float]]]:
    """页面上的横线 / 竖线（坐标仍是 pdfminer 的原点：左下角）。"""

    horiz: list[tuple[float, float, float]] = []
    vert: list[tuple[float, float, float]] = []
    for obj in _walk(page, pm, (pm.LTLine, pm.LTCurve)):
        if isinstance(obj, pm.LTLine):
            x0, y0, x1, y1 = (float(v) for v in obj.bbox)
            if abs(y1 - y0) <= 2.0 and abs(x1 - x0) >= 6.0:
                horiz.append((y0, min(x0, x1), max(x0, x1)))
            elif abs(x1 - x0) <= 2.0 and abs(y1 - y0) >= 6.0:
                vert.append((x0, min(y0, y1), max(y0, y1)))
            continue
        pts = [(float(a), float(b)) for a, b in getattr(obj, "pts", [])]
        for (ax, ay), (bx, by) in zip(pts, pts[1:]):
            if abs(ay - by) <= 2.0 and abs(ax - bx) >= 6.0:
                horiz.append((ay, min(ax, bx), max(ax, bx)))
            elif abs(ax - bx) <= 2.0 and abs(ay - by) >= 6.0:
                vert.append((ax, min(ay, by), max(ay, by)))
    return horiz, vert


def _cluster(values: list[float], tol: float = 2.0) -> list[float]:
    out: list[float] = []
    for value in sorted(values):
        if not out or value - out[-1] > tol:
            out.append(value)
        else:
            out[-1] = (out[-1] + value) / 2
    return out


@dataclass
class _Region:
    """一块由边框线围出来的表格区域（坐标已统一成页面左上角为原点）。"""

    x0: float
    x1: float
    ys: list[float]        # 行边界（自上而下，升序）
    xs: list[float]        # 列边界
    rows: list[list[str]] = field(default_factory=list)


def _merge_horizontal(horiz: list[tuple[float, float, float]], tol: float = 2.0
                      ) -> list[tuple[float, float, float]]:
    """同一行上被切开的多段横线合并成一条（列之间不合并）。"""

    out: list[list[float]] = []
    for y, x0, x1 in sorted(horiz):
        for entry in out:
            if abs(entry[0] - y) <= tol and x0 <= entry[2] + 4.0 and x1 >= entry[1] - 4.0:
                entry[0] = (entry[0] + y) / 2
                entry[1] = min(entry[1], x0)
                entry[2] = max(entry[2], x1)
                break
        else:
            out.append([y, x0, x1])
    return [(e[0], e[1], e[2]) for e in out]


def _merge_vertical(vert: list[tuple[float, float, float]], tol: float = 2.0
                    ) -> list[tuple[float, float, float]]:
    out: list[list[float]] = []
    for x, y0, y1 in sorted(vert):
        for entry in out:
            if abs(entry[0] - x) <= tol and y0 <= entry[2] + 4.0 and y1 >= entry[1] - 4.0:
                entry[0] = (entry[0] + x) / 2
                entry[1] = min(entry[1], y0)
                entry[2] = max(entry[2], y1)
                break
        else:
            out.append([x, y0, y1])
    return [(e[0], e[1], e[2]) for e in out]


def _table_regions(horiz: list[tuple[float, float, float]],
                   vert: list[tuple[float, float, float]],
                   page_w: float, page_h: float) -> list[_Region]:
    """从边框线里找出表格。

    思路是「连通性」而不是「近距离聚合」：横线与竖线只要相交（或端点相接）就属于
    同一张表 —— 页眉横线、跨页重复的表头、只画了外框的表格都能正确归拢；
    孤立的装饰性横线因为连不上竖线，自然不会被当成表格。
    """

    if len(horiz) < 2 or not vert:
        return []
    hs = _merge_horizontal(horiz)
    vs = _merge_vertical(vert)
    if len(hs) < 2 or not vs:
        return []
    tol = 3.0
    parent = list(range(len(hs) + len(vs)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for h_index, (y, x0, x1) in enumerate(hs):
        for v_index, (x, y0, y1) in enumerate(vs):
            if x0 - tol <= x <= x1 + tol and y0 - tol <= y <= y1 + tol:
                union(h_index, len(hs) + v_index)

    components: dict[int, tuple[list[int], list[int]]] = {}
    for index in range(len(hs)):
        components.setdefault(find(index), ([], []))[0].append(index)
    for index in range(len(vs)):
        root = find(len(hs) + index)
        if root in components:
            components[root][1].append(index)

    regions: list[_Region] = []
    for group_h, group_v in components.values():
        if not group_h or not group_v:
            continue                                    # 孤立横线 = 分隔线，不是表格
        x0 = min([hs[i][1] for i in group_h] + [vs[i][0] for i in group_v])
        x1 = max([hs[i][2] for i in group_h] + [vs[i][0] for i in group_v])
        ys = _cluster([hs[i][0] for i in group_h])
        xs = _cluster(sorted({round(vs[i][0], 1) for i in group_v} | {round(x0, 1), round(x1, 1)}))
        if len(ys) < 2 or len(xs) < 2:
            continue
        rows, cols = len(ys) - 1, len(xs) - 1
        cells = rows * cols
        if cells < 2 or cells > 400:
            continue
        y_low, y_high = min(ys), max(ys)
        if (x1 - x0) * (y_high - y_low) >= 0.9 * page_w * page_h:
            continue                                    # 整页外框不是表格
        if len(ys) - 1 < MIN_TABLE_ROWS and cols < 2:
            continue
        # 统一成「左上角为原点」：后面的段落 / 行坐标都用这套
        regions.append(_Region(x0=x0, x1=x1, ys=sorted(page_h - v for v in ys), xs=xs))

    # 大区域优先，丢掉被大区域基本包住的那些（同一张表被外框和内框各算一次）
    regions.sort(key=lambda r: (r.x1 - r.x0) * (max(r.ys) - min(r.ys)), reverse=True)
    kept: list[_Region] = []
    for region in regions:
        box = (region.x0, min(region.ys), region.x1, max(region.ys))
        inside = False
        for other in kept:
            obox = (other.x0, min(other.ys), other.x1, max(other.ys))
            if (box[0] >= obox[0] - 2 and box[2] <= obox[2] + 2
                    and box[1] >= obox[1] - 2 and box[3] <= obox[3] + 2):
                inside = True
                break
        if not inside:
            kept.append(region)
    return kept


def _fill_regions(regions: list[_Region], lines: list[_RawLine]) -> set[int]:
    """把文字行塞进表格格子，返回「已属于表格」的行下标。"""

    used: set[int] = set()
    for region in regions:
        ys_asc = sorted(region.ys)
        xs = sorted(region.xs)
        grid = [[[] for _ in range(len(xs) - 1)] for _ in range(len(ys_asc) - 1)]
        for index, line in enumerate(lines):
            cx = (line.x0 + line.x1) / 2
            cy = (line.top + line.bottom) / 2
            if not (region.x0 - 3 <= cx <= region.x1 + 3):
                continue
            if not (min(region.ys) - 3 <= cy <= max(region.ys) + 3):
                continue
            row = None
            for r in range(len(ys_asc) - 1):
                if ys_asc[r] - 1 <= cy <= ys_asc[r + 1] + 1:
                    row = r
                    break
            col = None
            for c in range(len(xs) - 1):
                if xs[c] - 1 <= cx <= xs[c + 1] + 1:
                    col = c
                    break
            if row is None or col is None:
                continue
            grid[row][col].append(line)
            used.add(index)
        region.rows = [["\n".join(l.text for l in sorted(cell, key=lambda l: l.top))
                        for cell in row] for row in grid]
    return used


# --------------------------------------------------------------------------- #
# 分栏 / 段落 / 对齐
# --------------------------------------------------------------------------- #


def _column_bands(lines: list[_RawLine], page_w: float) -> list[tuple[float, float]]:
    """找出通栏空白（栏沟槽），把页面切成若干栏。

    按 y 切片统计「这一段高度上有没有文字覆盖」：只有几乎整页都空着的位置才算沟槽，
    这样居中的大标题（只覆盖中间一小块）不会把两栏误判成一栏。
    """

    if len(lines) < 6:
        return [(0.0, page_w)]
    step = 4.0
    top = min(l.top for l in lines)
    bottom = max(l.bottom for l in lines)
    count = max(1, int((bottom - top) / step) + 1)
    buckets: list[list[tuple[float, float]]] = [[] for _ in range(count)]
    for line in lines:
        index = min(count - 1, max(0, int((line.top - top) / step)))
        buckets[index].append((line.x0, line.x1))
    slices: list[list[tuple[float, float]]] = []
    for bucket in buckets:
        if not bucket:
            continue
        bucket.sort()
        runs: list[tuple[float, float]] = []
        for x0, x1 in bucket:
            if runs and x0 <= runs[-1][1] + 2:
                runs[-1] = (runs[-1][0], max(runs[-1][1], x1))
            else:
                runs.append((x0, x1))
        slices.append(runs)
    if len(slices) < 4:
        return [(0.0, page_w)]

    x_min = min(s[0][0] for s in slices)
    x_max = max(s[-1][1] for s in slices)
    width = max(1, int(x_max - x_min))
    covered = [0] * (width + 1)
    for runs in slices:
        for x0, x1 in runs:
            a = max(0, int(x0 - x_min))
            b = min(width, int(x1 - x_min))
            for x in range(a, b + 1):
                covered[x] += 1
    total = len(slices)
    gutters: list[tuple[float, float]] = []
    for x, hits in enumerate(covered):
        if hits > 0.15 * total:
            continue
        if gutters and x - gutters[-1][1] <= 1:
            gutters[-1] = (gutters[-1][0], x)
        else:
            gutters.append((x, x))
    bands: list[tuple[float, float]] = []
    cursor = x_min
    for a, b in gutters:
        left, right = a + x_min, b + x_min
        if right - left < 10.0 or left <= cursor + 2 or right >= x_max - 2:
            continue
        bands.append((cursor, left))
        cursor = right
    if not bands:
        return [(x_min, x_max)]
    bands.append((cursor, x_max))
    return bands


def _join_lines(parts: list[str]) -> str:
    out = ""
    for part in parts:
        part = part.strip()
        if not part:
            continue
        if not out:
            out = part
        elif _CJK.search(out[-1]) or _CJK.search(part[0]):
            out += part
        elif out.endswith("-") and re.match(r"^[a-z]", part):
            out = out[:-1] + part
        else:
            out += " " + part
    return out


def _para_from_lines(lines: list[_RawLine], indent_ref: float, align_left: float,
                     align_right: float, page_w: float, body_size: float) -> Para:
    """把若干行合成一段。

    缩进参照「本栏最左边」（多栏排版时左栏左缘），对齐参照「页面版心」——
    两者不能混：用文字最外沿当右侧参照时，一段特别宽的行（比如居中大标题）
    会把自己判成右对齐。
    """

    lines = sorted(lines, key=lambda l: l.top)
    text = _join_lines([l.text for l in lines])
    size = Counter(round(l.size, 1) for l in lines).most_common(1)[0][0]
    lefts = [l.x0 for l in lines]
    rights = [l.x1 for l in lines]
    min_left, max_right = min(lefts), max(rights)
    left_gap = min_left - align_left
    right_gap = align_right - max_right
    title_gap = max(8.0, 0.06 * (max_right - min_left))
    block_center = (min_left + max_right) / 2
    area_center = (align_left + align_right) / 2

    align = "left"
    if (len(lines) >= 3 and max(l - min_left for l in lefts) <= 2.0
            and max(max_right - r for r in rights[:-1]) <= 3.0
            and (max_right - rights[-1]) > 4.0):
        align = "justify"
    elif (left_gap > 4.0 and right_gap > 4.0
          and (abs(block_center - page_w / 2) <= max(12.0, 0.03 * page_w)
               or abs(block_center - area_center) <= title_gap)):
        # 居中看的是「这一块相对页面 / 版心是否居中」，不能只看左右空隙相等：
        # 大标题常常比正文列还宽，用正文外沿当参照会把它判成右对齐。
        align = "center"
    elif left_gap > 6.0 and right_gap <= 6.0:
        align = "right"

    heading = False
    level = 0
    if size >= max(body_size + 1.2, body_size * 1.12):
        if size >= body_size * 1.7:
            level = 1
        elif size >= body_size * 1.35:
            level = 2
        else:
            level = 3
        # 长段落很少是标题；字号明显更大时仍然当标题
        heading = len(text) <= 60 or size >= body_size * 1.35
    leading = 0.0
    if len(lines) >= 2:
        gaps = [lines[i + 1].top - lines[i].top for i in range(len(lines) - 1)]
        gaps = [g for g in gaps if 0 < g < size * 4]
        if gaps:
            leading = sum(gaps) / len(gaps)
    return Para(
        kind="heading" if heading else "paragraph",
        text=text, level=level, size=float(size),
        bold=(bool(lines) and all(l.bold for l in lines)) or heading,
        italic=bool(lines) and all(l.italic for l in lines),
        # 居中 / 右对齐的行由对齐方式定位，再加左缩进会把它们推偏
        align=align,
        indent_left=0.0 if align in ("center", "right") else max(0.0, min_left - indent_ref),
        leading=leading,
        x=min_left, y=lines[0].top,
        lines=[ParaLine(text=l.text, x=l.x0, y=l.top, width=max(1.0, l.x1 - l.x0),
                        size=l.size, bold=l.bold, italic=l.italic) for l in lines],
    )


def _group_paragraphs(lines: list[_RawLine], body_size: float, indent_ref: float,
                      align_left: float, align_right: float,
                      page_w: float) -> list[Para]:
    out: list[Para] = []
    current: list[_RawLine] = []

    def flush() -> None:
        if current:
            out.append(_para_from_lines(list(current), indent_ref, align_left,
                                        align_right, page_w, body_size))
            current.clear()

    for line in sorted(lines, key=lambda l: (l.top, l.x0)):
        if not current:
            current.append(line)
            continue
        prev = current[-1]
        gap = line.top - prev.bottom
        same = (gap <= max(3.0, 0.75 * max(prev.height, line.height))
                and abs(line.x0 - current[0].x0) <= 10.0
                and abs(line.size - prev.size) <= 1.2
                and line.x0 < prev.x1 + 40.0)      # 明显另起一块 → 不合并
        if same:
            current.append(line)
        else:
            flush()
            current.append(line)
    flush()
    return out


def _page_margins(lines: list[_RawLine], page_w: float, page_h: float
                  ) -> tuple[float, float, float, float]:
    """从正文行的外接范围反推页边距（夹在合理区间，避免个别行把版心撑爆）。"""

    if not lines:
        return (DEFAULT_MARGIN,) * 4
    clamp = lambda v: max(28.0, min(150.0, v))          # noqa: E731
    return (clamp(min(l.top for l in lines)),
            clamp(page_h - max(l.bottom for l in lines)),
            clamp(min(l.x0 for l in lines)),
            clamp(page_w - max(l.x1 for l in lines)))


def _png(width: int, height: int, channels: int, raster: bytes) -> bytes:
    """把手写 PNG 打包好（标准库 zlib + struct，省掉 Pillow 依赖）。"""

    import struct
    import zlib

    color = {1: 0, 3: 2, 4: 6}.get(channels, 2)
    stride = width * channels
    raw = bytearray()
    for y in range(height):
        raw.append(0)                                    # filter: none
        raw += raster[y * stride:(y + 1) * stride]

    def chunk(tag: bytes, payload: bytes) -> bytes:
        return (struct.pack(">I", len(payload)) + tag + payload
                + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF))

    head = struct.pack(">IIBBBBB", width, height, 8, color, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", head)
            + chunk(b"IDAT", zlib.compress(bytes(raw), 6)) + chunk(b"IEND", b""))


def _image_bytes(obj: Any) -> tuple[bytes, str]:
    """把一个 PDF 图像对象变成 (字节, 扩展名)；拿不到就返回空。"""

    stream = getattr(obj, "stream", None)
    if stream is None:
        return b"", ""
    filters = "".join(str(f[0]) for f in (stream.get_filters() or []))
    if "DCTDecode" in filters:
        raw = stream.get_rawdata()
        if raw[:3] == b"\xff\xd8\xff":
            return raw, "jpg"
        return b"", ""
    try:
        data = stream.get_data()
    except Exception:                                    # noqa: BLE001
        return b"", ""
    width, height = getattr(obj, "srcsize", (0, 0))
    if not width or not height or not data:
        return b"", ""
    if len(data) % (width * height):
        return b"", ""
    channels = len(data) // (width * height)
    if channels == 4:
        color_space = str(stream.get_any("ColorSpace") or "")
        if "CMYK" not in color_space.upper():
            return b"", ""
        # CMYK → RGB（不做色彩管理，够用来对照版式）
        rgb = bytearray()
        for i in range(0, len(data), 4):
            c, m, y, k = (v / 255 for v in data[i:i + 4])
            rgb += bytes((int(255 * (1 - c) * (1 - k)), int(255 * (1 - m) * (1 - k)),
                          int(255 * (1 - y) * (1 - k))))
        return _png(width, height, 3, bytes(rgb)), "png"
    if channels not in (1, 3):
        return b"", ""
    return _png(width, height, channels, data), "png"


def _page_images(images: list[Any], page_h: float, limit: int = 40) -> list[Image]:
    """页面里的位图（Flate 光栅转 PNG、DCT 原样内嵌 JPEG，其它编码跳过）。"""

    out: list[Image] = []
    for obj in images[:limit]:
        data, ext = _image_bytes(obj)
        if not data:
            continue
        x0, y0, x1, y1 = (float(v) for v in obj.bbox)
        if (x1 - x0) < 3 or (y1 - y0) < 3:
            continue
        out.append(Image(data=data, ext=ext, width=max(3.0, x1 - x0),
                         height=max(3.0, y1 - y0), x=x0, y=page_h - y1))
    return out


def _pdf_page(page: Any, pm: _PdfMiner, fixes: Optional[list[int]] = None,
              max_images: int = 40) -> Page:
    page_w, page_h = float(page.width), float(page.height)
    raw = _lines_of_page(page, pm, page_h, fixes)
    horiz, vert = _segments_of_page(page, pm)
    regions = _table_regions(horiz, vert, page_w, page_h) if horiz else []
    in_table = _fill_regions(regions, raw) if regions else set()
    free = [line for index, line in enumerate(raw) if index not in in_table]

    if free:
        m_top, m_bottom, m_left, m_right = _page_margins(free, page_w, page_h)
    else:
        m_top, m_bottom, m_left, m_right = (DEFAULT_MARGIN,) * 4
    page_out = Page(width=page_w, height=page_h, margin_top=m_top,
                    margin_bottom=m_bottom, margin_left=m_left, margin_right=m_right)

    bands = _column_bands(free, page_w)
    grouped: list[tuple[float, float, Any]] = []      # (栏序, 纵向位置, 元素)
    for index, (bx0, bx1) in enumerate(bands):
        band_lines = [l for l in free if bx0 - 1 <= (l.x0 + l.x1) / 2 <= bx1 + 1]
        if not band_lines:
            continue
        sizes: Counter = Counter()
        for line in band_lines:
            sizes[round(line.size, 1)] += max(1, len(line.text))
        body_size = sizes.most_common(1)[0][0]
        for para in _group_paragraphs(band_lines, body_size,
                                      min(l.x0 for l in band_lines),
                                      m_left, page_w - m_right, page_w):
            grouped.append((float(index), para.y, para))
    for region in regions:
        cx = (region.x0 + region.x1) / 2
        band = 0.0
        for index, (bx0, bx1) in enumerate(bands):
            if bx0 - 1 <= cx <= bx1 + 1:
                band = float(index)
                break
        rows = [r for r in region.rows if any(c.strip() for c in r)]
        if not rows:
            continue
        xs = sorted(region.xs)
        table = Table(rows=rows, widths=[b - a for a, b in zip(xs, xs[1:])],
                      size=9.5, x=region.x0, y=min(region.ys),
                      indent_left=max(0.0, region.x0 - m_left))
        grouped.append((band, table.y, table))

    figures: list[Any] = []
    for obj in _walk(page, pm, (pm.LTImage,)):
        x0, y0, x1, y1 = (float(v) for v in obj.bbox)
        if (x1 - x0) >= 6 and (y1 - y0) >= 6:
            figures.append(obj)
    figures.sort(key=lambda o: -o.bbox[3])
    if figures:
        images = _page_images(figures, page_h, max_images)
        if images:
            for image in images:
                band = 0.0
                for index, (bx0, bx1) in enumerate(bands):
                    if bx0 - 1 <= image.x + image.width / 2 <= bx1 + 1:
                        band = float(index)
                        break
                grouped.append((band, image.y, image))
        else:
            for obj in figures[:max_images]:
                x0, y0, x1, y1 = (float(v) for v in obj.bbox)
                placeholder = Para(text=f"［图片：{x1 - x0:.0f}×{y1 - y0:.0f} pt］",
                                   size=9.0, x=x0, y=page_h - y1, align="center")
                grouped.append((0.0, placeholder.y, placeholder))

    grouped.sort(key=lambda item: (item[0], item[1], item[2].x))
    page_out.items = [item for _band, _y, item in grouped]

    # 段落间距：按与原稿相邻元素的垂直间隙折算
    prev_bottom: Optional[float] = None
    for item in page_out.items:
        if isinstance(item, Para):
            if prev_bottom is None:
                item.space_before = max(0.0, min(240.0, item.y - m_top))
            else:
                item.space_before = max(0.0, min(48.0, item.y - prev_bottom - item.size * 1.15))
            if item.lines:
                last = item.lines[-1]
                prev_bottom = last.y + max(last.size * 1.25, item.size * 1.25)
            else:
                prev_bottom = item.y + item.size * 1.25
        elif isinstance(item, Table):
            prev_bottom = item.y + max(6.0, len(item.rows) * item.size * 2.4)
    return page_out


def from_pdf(name: str, data: bytes, max_pages: int = 50) -> LayoutDoc:
    """数字版 PDF → 按坐标还原的版面模型。"""

    pm = _PdfMiner()
    notes: list[str] = []
    pages: list[Page] = []
    fixes = [0]          # 未映射字形（(cid:NNN)）的替换次数
    laparams = pm.LAParams(line_margin=0.35, char_margin=1.5, word_margin=0.1,
                           boxes_flow=None, detect_vertical=False, all_texts=True)
    try:
        for index, page in enumerate(pm.extract_pages(io.BytesIO(data), laparams=laparams)):
            if index >= max_pages:
                notes.append(f"页数超过上限，只还原了前 {max_pages} 页")
                break
            pages.append(_pdf_page(page, pm, fixes))
    except Exception as exc:                             # noqa: BLE001
        raise LayoutUnavailable(f"PDF 版式解析失败：{type(exc).__name__}: {exc}") from exc
    if not pages:
        raise LayoutUnavailable("PDF 没有可解析的页面")
    if fixes[0]:
        notes.append(f"原稿里有 {fixes[0]} 处字形没有 Unicode 映射，"
                     f"已按最确定的一项（{list(_CID_FIXES)[0]} → "
                     f"{list(_CID_FIXES.values())[0]}）还原；其余保持原样。")
    return LayoutDoc(pages=pages, engine="pdf-layout", source_name=name, notes=notes)


# --------------------------------------------------------------------------- #
# OCR 结构化结果（Markdown / HTML 表格）→ 版面模型
# --------------------------------------------------------------------------- #


_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_BULLET = re.compile(r"^(\s*)[-*+]\s+(.*)$")
_ORDERED = re.compile(r"^(\s*)(\d+)[.)、]\s+(.*)$")
_QUOTE = re.compile(r"^\s*>\s?(.*)$")
_RULE = re.compile(r"^\s*(?:-{3,}|\*{3,}|_{3,})\s*$")
_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)*\|?\s*$")
_FENCE = re.compile(r"^\s*(```|~~~)")
_IMAGE_ONLY = re.compile(r"^\s*!\[([^\]]*)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)\s*$")

_BODY_SIZE = 10.5
_HEADING_SIZE = {1: 16.0, 2: 13.5, 3: 12.0, 4: 11.0, 5: 10.5, 6: 10.5}


def _md_table_rows(lines: list[str]) -> list[list[str]]:
    return [[c.strip() for c in line.strip().strip("|").split("|")] for line in lines]


def _html_table_rows(fragment: str) -> list[list[str]]:
    """PP-StructureV3 的表格是 HTML：按行列取回文字（colspan 只占位，不合并）。"""

    from html.parser import HTMLParser

    class _Parser(HTMLParser):
        def __init__(self) -> None:
            super().__init__(convert_charrefs=True)
            self.rows: list[list[str]] = []
            self._row: Optional[list[str]] = None
            self._cell: Optional[list[str]] = None
            self._span = 1

        def handle_starttag(self, tag: str, attrs) -> None:
            if tag == "tr":
                self._row = []
            elif tag in ("td", "th") and self._row is not None:
                self._cell = []
                self._span = 1
                for key, value in attrs:
                    if key == "colspan":
                        try:
                            self._span = max(1, min(20, int(value)))
                        except (TypeError, ValueError):
                            self._span = 1

        def handle_endtag(self, tag: str) -> None:
            if tag in ("td", "th") and self._cell is not None and self._row is not None:
                self._row.append(re.sub(r"\s+", " ", "".join(self._cell)).strip())
                self._row.extend([""] * (self._span - 1))
                self._cell = None
            elif tag == "tr" and self._row is not None:
                self.rows.append(self._row)
                self._row = None

        def handle_data(self, data: str) -> None:
            if self._cell is not None:
                self._cell.append(data)

    parser = _Parser()
    try:
        parser.feed(fragment)
    except Exception:                                    # noqa: BLE001
        return []
    return [row for row in parser.rows if any(c for c in row)]


def _md_table_widths(cols: int, content_w: float, rows: list[list[str]]) -> list[float]:
    weights = []
    for col in range(cols):
        longest = max((len(r[col]) if col < len(r) else 0) for r in rows) if rows else 1
        weights.append(max(4, min(40, longest)))
    total = sum(weights) or 1
    return [content_w * w / total for w in weights]


def from_markdown(markdown: str, *, name: str = "", engine: str = "ocr-markdown",
                  size: float = _BODY_SIZE,
                  notes: Optional[list[str]] = None) -> LayoutDoc:
    """OCR 的结构化结果（Markdown + HTML 表格）→ 版面模型（按结构还原）。"""

    text = (markdown or "").replace("\r\n", "\n").replace("\r", "\n")
    page = Page()
    content_w = page.width - page.margin_left - page.margin_right
    items: list[Any] = []
    buf: list[str] = []
    in_fence = False

    def flush() -> None:
        if buf:
            joined = _join_lines(buf)
            if joined:
                items.append(Para(text=joined, size=size))
            buf.clear()

    lines = text.split("\n")
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if _FENCE.match(line):
            in_fence = not in_fence
            i += 1
            continue
        if in_fence:
            buf.append(line)
            i += 1
            continue
        if not stripped:
            flush()
            i += 1
            continue
        if _RULE.match(line):
            flush()
            i += 1
            continue
        heading = _HEADING.match(line)
        if heading:
            flush()
            level = len(heading.group(1))
            items.append(Para(kind="heading", text=heading.group(2).strip(), level=level,
                              size=_HEADING_SIZE.get(level, size), bold=True))
            i += 1
            continue
        if stripped.lower().startswith("<table"):
            flush()
            fragment = []
            while i < len(lines):
                fragment.append(lines[i])
                if "</table>" in lines[i].lower():
                    break
                i += 1
            rows = _html_table_rows("\n".join(fragment))
            cols = max((len(r) for r in rows), default=0)
            if rows and cols:
                items.append(Table(rows=rows, widths=_md_table_widths(cols, content_w, rows),
                                   header=False, size=size - 1.0))
            i += 1
            continue
        if "|" in line and i + 1 < len(lines) and _TABLE_SEP.match(lines[i + 1]):
            flush()
            block = [line]
            j = i + 2
            while j < len(lines) and "|" in lines[j] and lines[j].strip():
                block.append(lines[j])
                j += 1
            rows = _md_table_rows(block)
            cols = max((len(r) for r in rows), default=0)
            if rows and cols:
                items.append(Table(rows=rows, widths=_md_table_widths(cols, content_w, rows),
                                   header=True, size=size - 1.0))
            i = j
            continue
        image = _IMAGE_ONLY.match(line)
        if image:
            flush()
            items.append(Para(text=f"［图片：{image.group(1) or image.group(2)}］",
                              size=size - 1.0, align="center"))
            i += 1
            continue
        bullet = _BULLET.match(line) or _ORDERED.match(line)
        if bullet:
            flush()
            indent = (len(bullet.group(1)) // 2) * 18.0
            items.append(Para(text=bullet.group(0).strip(), size=size, indent_left=indent))
            i += 1
            continue
        quote = _QUOTE.match(line)
        if quote:
            buf.append(quote.group(1))
            i += 1
            continue
        buf.append(stripped)
        i += 1
    flush()
    page.items = items
    out_notes = list(notes or [])
    if engine == "ocr-markdown":
        out_notes.append("OCR 结果只有结构、没有坐标：按标题 / 段落 / 表格层级还原，"
                         "行位置不会逐行对齐；数字版 PDF 才走坐标还原。")
    return LayoutDoc(pages=[page], engine=engine, source_name=name, notes=out_notes)


def from_text(text: str, *, name: str = "", engine: str = "text",
              notes: Optional[list[str]] = None) -> LayoutDoc:
    """纯文本 → 版面模型：空行分段，其余按正文排。"""

    body = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    return from_markdown(body, name=name, engine=engine, notes=notes)


# --------------------------------------------------------------------------- #
# 预览（与 Word 导出共用同一份模型）
# --------------------------------------------------------------------------- #


def _esc(text: str) -> str:
    return html_lib.escape(str(text), quote=False)


def _runs_html(para: Para) -> str:
    if not para.runs:
        return _esc(para.text).replace("\n", "<br>")
    out = []
    for text, masked in para.runs:
        body = _esc(text).replace("\n", "<br>")
        out.append(f'<mark class="mk">{body}</mark>' if masked else body)
    return "".join(out)


def _para_css(para: Para) -> str:
    parts = [f"font-size:{para.size / _BODY_SIZE * 100:.0f}%"]
    if para.bold:
        parts.append("font-weight:700")
    if para.italic:
        parts.append("font-style:italic")
    if para.align in ("center", "right", "justify"):
        parts.append(f"text-align:{para.align}")
    if para.indent_left:
        parts.append(f"margin-left:{para.indent_left / para.size:.2f}em")
    if para.space_before:
        parts.append(f"margin-top:{para.space_before / para.size:.2f}em")
    if para.leading:
        parts.append(f"line-height:{max(1.0, para.leading / para.size):.2f}")
    return ";".join(parts)


def preview_html(doc: LayoutDoc) -> str:
    """把版面模型渲染成 HTML 预览（页面尺寸按 1pt = 1px 呈现，供版式对照）。"""

    out: list[str] = []
    total = len(doc.pages)
    for index, page in enumerate(doc.pages, start=1):
        # 预览按 1pt = 1px 呈现：宽度写死，窄窗口下由容器横向滚动，
        # 这样字号 / 缩进 / 表格列宽的比例才和原稿一致。
        out.append(
            f'<section class="pg-sheet" style="width:{page.width:.0f}px">'
            f'<div class="pg-meta">第 {index} / {total} 页 · '
            f'{page.width:.0f}×{page.height:.0f} pt</div>'
            f'<div class="pg-body" style="padding:{page.margin_top:.0f}px '
            f'{page.margin_right:.0f}px {page.margin_bottom:.0f}px '
            f'{page.margin_left:.0f}px">')
        for item in page.items:
            if isinstance(item, Para):
                tag = "h4" if item.kind == "heading" else "p"
                cls = "pg-h" if item.kind == "heading" else "pg-p"
                out.append(f'<{tag} class="{cls}" style="{_para_css(item)}">'
                           f'{_runs_html(item)}</{tag}>')
            elif isinstance(item, Table):
                total_w = sum(item.widths) or 1.0
                cols = "".join(f'<col style="width:{w / total_w * 100:.2f}%"/>'
                               for w in item.widths)
                rows = []
                for r, row in enumerate(item.rows):
                    cells = []
                    for col in range(len(item.widths)):
                        value = row[col] if col < len(row) else ""
                        tag = "th" if (item.header and r == 0) else "td"
                        cells.append(f"<{tag}>{_esc(value)}</{tag}>")
                    rows.append(f"<tr>{''.join(cells)}</tr>")
                out.append('<div class="pg-tbl" style="margin-left:'
                           f'{item.indent_left:.0f}px"><table style="font-size:'
                           f'{item.size / _BODY_SIZE * 100:.0f}%"><colgroup>{cols}'
                           f"</colgroup>{''.join(rows)}</table></div>")
            elif isinstance(item, Image):
                if item.data and len(item.data) <= 400_000:
                    kind = "jpeg" if item.ext == "jpg" else item.ext
                    src = (f"data:image/{kind};base64,"
                           f"{base64.b64encode(item.data).decode('ascii')}")
                    out.append(f'<img class="pg-img" src="{src}" '
                               f'style="width:{item.width:.0f}px" alt="">')
                else:
                    out.append(f'<div class="pg-img-ph">［图片 {item.width:.0f}×'
                               f'{item.height:.0f} pt］</div>')
        out.append("</div></section>")
    return "".join(out)


def outline(doc: LayoutDoc) -> list[dict]:
    """结构摘要（页面右侧的标题清单用）。"""

    out: list[dict] = []
    for page_index, page in enumerate(doc.pages, start=1):
        for item in page.items:
            if isinstance(item, Para) and item.kind == "heading":
                out.append({"page": page_index, "level": item.level or 1,
                            "text": item.text[:80]})
    return out
