"""文件脱敏 → 可编辑 Word（版式还原）。

页面「文件脱敏」的后端：把一份 PDF / 图片 / Word 变成**可以在 Word 里继续编辑**的
.docx，版式尽量贴回原稿（页边距、字号、居中标题、缩进、表格、图片都在），
导出前可以选择把敏感信息遮掉（默认不遮，纯转换）。

三条路径，页面上会标出用的哪一条，保真度不一样：

* **数字版 PDF**：``page_layout.from_pdf`` 用 pdfminer 读到逐行坐标 → 高保真；
* **扫描件 / 图片**：本地没有文字层，转内网 OCR 拿结构化 Markdown → 结构还原；
* **Word / 文本**：直接按结构还原（本来就没有版式坐标）。

脱敏是「导出前的一道文本改写」，只影响这次输出，不动原始文件：手机号 / 身份证 /
银行卡 / 邮箱 / 统一社会信用代码 / 金额，外加自定义关键词。

导出 .docx 用标准库 ``zipfile`` 手写 OOXML（与 :mod:`comps_agent.export` 同一套做法），
不引第三方依赖；两种还原模式：

* ``flow``：段落 + 真表格，自然排版，改起来顺手（默认）；
* ``absolute``：每行文字按原坐标浮动定位（表格 / 图片也是浮动对象），逐行贴合原稿。
"""

from __future__ import annotations

import re
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from . import page_layout as pl

PT = 20.0            # 1pt = 20 twips
EMU = 12700.0        # 1pt = 12700 EMU


# --------------------------------------------------------------------------- #
# 脱敏规则
# --------------------------------------------------------------------------- #


def _keep(head: int, tail: int) -> Callable[[str], str]:
    def mask(value: str) -> str:
        if len(value) <= head + tail:
            return "*" * len(value)
        return value[:head] + "*" * (len(value) - head - tail) + value[-tail:]
    return mask


def _mask_email(value: str) -> str:
    local, _, domain = value.partition("@")
    if not domain:
        return "*" * len(value)
    return f"{local[:1]}***@{domain}"


_SAMPLES = {"phone": "13812345678", "idcard": "11010119900307123X",
            "bank": "6222021234567890123", "email": "zhangsan@example.com",
            "uscc": "91310115MA1K35QJ7X", "amount": "1234.56万元"}


@dataclass(frozen=True)
class Rule:
    id: str
    title: str
    pattern: re.Pattern
    token: str
    masker: Callable[[str], str]
    note: str = ""

    def mask(self, value: str, style: str) -> str:
        if style == "partial":
            try:
                return self.masker(value)
            except Exception:                            # noqa: BLE001
                return self.token
        return self.token


RULES: tuple[Rule, ...] = (
    Rule("phone", "手机号", re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"),
         "[手机号]", _keep(3, 4), "保留前 3 后 4 位"),
    Rule("idcard", "身份证号",
         re.compile(r"(?<!\d)[1-9]\d{5}(?:19|20)\d{2}"
                    r"(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)"),
         "[身份证]", _keep(6, 4), "18 位，保留前 6 后 4 位"),
    Rule("bank", "银行卡号", re.compile(r"(?<!\d)\d{16,19}(?!\d)"),
         "[银行卡]", _keep(4, 4), "16~19 位纯数字，保留前 4 后 4 位"),
    Rule("email", "邮箱", re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", re.UNICODE),
         "[邮箱]", _mask_email, "保留域名"),
    Rule("uscc", "统一社会信用代码",
         re.compile(r"(?<![0-9A-Z])[0-9A-HJ-NPQRTUWXY]{2}\d{6}"
                    r"[0-9A-HJ-NPQRTUWXY]{10}(?![0-9A-Z])"),
         "[统一社会信用代码]", _keep(4, 4), "18 位，保留前 4 后 4 位"),
    Rule("amount", "金额",
         re.compile(r"(?:[￥¥]\s?\d[\d,]*(?:\.\d+)?"
                    r"|\d[\d,]*(?:\.\d{1,2})?\s?(?:万元|亿元|万美元|美元|元))"),
         "[金额]", lambda v: v[:1] + "*" * max(3, len(v) - 1),
         "带币种符号或「元 / 万元 / 亿元」的金额"),
)

RULES_BY_ID = {rule.id: rule for rule in RULES}


def rules_meta() -> list[dict]:
    """给前端渲染勾选项（规则只在后端定义，避免两边各写一份）。"""

    return [{"id": r.id, "title": r.title, "note": r.note, "token": r.token,
             "sample": r.mask(_SAMPLES.get(r.id, "示例"), "partial")}
            for r in RULES]


def _custom_rules(keywords: list[str]) -> list[Rule]:
    out: list[Rule] = []
    for index, word in enumerate(keywords):
        word = (word or "").strip()
        if not word:
            continue
        out.append(Rule(
            f"custom{index}", f"自定义：{word[:12]}", re.compile(re.escape(word)),
            "[已脱敏]", lambda v: v[:1] + "*" * max(1, len(v) - 1), "自定义关键词"))
    return out


def _scan(text: str, rules: list[Rule]) -> list[tuple[int, int, Rule, str]]:
    """按「最左优先、长的优先」挑出不重叠的命中区间。"""

    found: list[tuple[int, int, Rule, str]] = []
    for rule in rules:
        for match in rule.pattern.finditer(text):
            if match.group(0).strip():
                found.append((match.start(), match.end(), rule, match.group(0)))
    found.sort(key=lambda item: (item[0], -(item[1] - item[0])))
    chosen: list[tuple[int, int, Rule, str]] = []
    cursor = -1
    for start, end, rule, value in found:
        if start < cursor:
            continue
        chosen.append((start, end, rule, value))
        cursor = end
    return chosen


def redact(doc: pl.LayoutDoc, rule_ids: list[str], keywords: Optional[list[str]] = None,
           style: str = "token") -> dict:
    """按规则改写版面模型里的文字，返回命中统计（只回遮罩后的样例，不回原值）。"""

    rules = [RULES_BY_ID[r] for r in rule_ids if r in RULES_BY_ID]
    rules += _custom_rules(list(keywords or []))
    report: dict = {"enabled": bool(rules), "rules": [], "total": 0}
    if not rules:
        return report
    hits: dict[str, dict] = {}

    def rewrite(text: str, track: bool = True) -> tuple[str, list[tuple[str, bool]]]:
        """改一段文字。``track=False`` 用于同一段落的逐行文本——那只是绝对定位模式下
        的副本，命中数不能跟着翻倍。"""

        found = _scan(text, rules)
        if not found:
            return text, []
        runs: list[tuple[str, bool]] = []
        cursor = 0
        for start, end, rule, value in found:
            if start > cursor:
                runs.append((text[cursor:start], False))
            masked = rule.mask(value, style)
            runs.append((masked, True))
            if track:
                entry = hits.setdefault(rule.id, {"id": rule.id, "title": rule.title,
                                                  "count": 0, "samples": []})
                entry["count"] += 1
                if len(entry["samples"]) < 5 and masked not in entry["samples"]:
                    entry["samples"].append(masked)
            cursor = end
        if cursor < len(text):
            runs.append((text[cursor:], False))
        return "".join(run[0] for run in runs), runs

    for page in doc.pages:
        for item in page.items:
            if isinstance(item, pl.Para):
                text, runs = rewrite(item.text)
                if runs:
                    item.text = text
                    item.runs = runs
                    for line in item.lines:
                        line.text = rewrite(line.text, track=False)[0]
            elif isinstance(item, pl.Table):
                for row in item.rows:
                    for index, cell in enumerate(row):
                        row[index] = rewrite(cell)[0]
    report["rules"] = sorted(hits.values(), key=lambda entry: -entry["count"])
    report["total"] = sum(entry["count"] for entry in report["rules"])
    return report


# --------------------------------------------------------------------------- #
# .docx（标准库手写 OOXML）
# --------------------------------------------------------------------------- #


_XMLEAD = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
_WNS = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
_RNS = 'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
_WPNS = ('xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing" '
         'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
         'xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture"')
_PIC_URI = "http://schemas.openxmlformats.org/drawingml/2006/picture"

_CONTENT_TYPES = _XMLEAD + """
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Default Extension="png" ContentType="image/png"/>
  <Default Extension="jpg" ContentType="image/jpeg"/>
  <Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
  <Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>
  <Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>
  <Override PartName="/docProps/app.xml" ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/>
</Types>"""

_RELS = _XMLEAD + """
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
  <Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>
  <Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/extended-properties" Target="docProps/app.xml"/>
</Relationships>"""

# 正文默认「两端对齐 + 宋体 10.5pt」，与中文公文/报告的常见观感一致；
# 标题层级也在这里注册，这样 Word 的导航窗格能直接按标题跳。
_STYLES = _XMLEAD + f"""
<w:styles {_WNS}>
  <w:docDefaults>
    <w:rPrDefault><w:rPr>
      <w:rFonts w:ascii="Times New Roman" w:eastAsia="宋体" w:hAnsi="Times New Roman"/>
      <w:sz w:val="21"/><w:szCs w:val="21"/>
    </w:rPr></w:rPrDefault>
    <w:pPrDefault><w:pPr><w:widowControl w:val="0"/><w:jc w:val="both"/></w:pPr></w:pPrDefault>
  </w:docDefaults>
  <w:style w:type="paragraph" w:default="1" w:styleId="Normal">
    <w:name w:val="Normal"/><w:qFormat/>
  </w:style>
  <w:style w:type="paragraph" w:styleId="Heading1">
    <w:name w:val="heading 1"/><w:basedOn w:val="Normal"/><w:qFormat/>
    <w:pPr><w:keepNext/><w:outlineLvl w:val="0"/></w:pPr>
    <w:rPr><w:rFonts w:eastAsia="黑体"/><w:b/><w:sz w:val="32"/><w:szCs w:val="32"/></w:rPr>
  </w:style>
  <w:style w:type="paragraph" w:styleId="Heading2">
    <w:name w:val="heading 2"/><w:basedOn w:val="Normal"/><w:qFormat/>
    <w:pPr><w:keepNext/><w:outlineLvl w:val="1"/></w:pPr>
    <w:rPr><w:rFonts w:eastAsia="黑体"/><w:b/><w:sz w:val="28"/><w:szCs w:val="28"/></w:rPr>
  </w:style>
  <w:style w:type="paragraph" w:styleId="Heading3">
    <w:name w:val="heading 3"/><w:basedOn w:val="Normal"/><w:qFormat/>
    <w:pPr><w:keepNext/><w:outlineLvl w:val="2"/></w:pPr>
    <w:rPr><w:rFonts w:eastAsia="黑体"/><w:b/><w:sz w:val="24"/><w:szCs w:val="24"/></w:rPr>
  </w:style>
</w:styles>"""


def _esc(text: str) -> str:
    return (str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;"))


def _rpr(size: float, bold: bool, italic: bool, heading: bool = False,
         masked: bool = False) -> str:
    """Run 属性。顺序按 CT_RPr 的 schema 排，写错顺序 Word 会判定文件损坏。"""

    east = "黑体" if (heading or bold) else "宋体"
    parts = [f'<w:rFonts w:ascii="Times New Roman" w:eastAsia="{east}" '
             'w:hAnsi="Times New Roman" w:cs="Times New Roman"/>']
    if bold:
        parts.append("<w:b/><w:bCs/>")
    if italic:
        parts.append("<w:i/><w:iCs/>")
    half = max(2, round(size * 2))
    parts.append(f'<w:sz w:val="{half}"/><w:szCs w:val="{half}"/>')
    if masked:
        parts.append('<w:highlight w:val="yellow"/>')
    return f"<w:rPr>{''.join(parts)}</w:rPr>"


def _text_runs(text: str, rpr: str) -> str:
    """一段文字 → run 序列（换行转 <w:br/>，制表符转 <w:tab/>）。"""

    out: list[str] = []
    for index, piece in enumerate(_esc(text).split("\n")):
        if index:
            out.append(f"<w:r>{rpr}<w:br/></w:r>")
        if "\t" in piece:
            chunks = piece.split("\t")
            for c_index, chunk in enumerate(chunks):
                if c_index:
                    out.append(f"<w:r>{rpr}<w:tab/></w:r>")
                if chunk:
                    out.append(f'<w:r>{rpr}<w:t xml:space="preserve">{chunk}</w:t></w:r>')
        else:
            out.append(f'<w:r>{rpr}<w:t xml:space="preserve">{piece}</w:t></w:r>')
    return "".join(out) or f"<w:r>{rpr}<w:t/></w:r>"


@dataclass
class _ParaSpec:
    size: float = 10.5
    bold: bool = False
    italic: bool = False
    align: str = "left"
    indent_left: float = 0.0
    space_before: float = 0.0
    leading: float = 0.0
    heading: int = 0                             # 0 = 非标题，1~3 = 标题层级
    frame: Optional[tuple[float, float, float]] = None   # x, y, 宽度（pt，页面左上角为原点）


def _ppr(spec: _ParaSpec) -> str:
    """段落属性。顺序：pStyle → pageBreakBefore → framePr → spacing → ind → jc → outlineLvl。"""

    parts: list[str] = []
    if spec.heading:
        parts.append(f'<w:pStyle w:val="Heading{min(max(spec.heading, 1), 3)}"/>')
    if spec.frame:
        x, y, width = spec.frame
        parts.append(
            f'<w:framePr w:w="{max(200, round(width * PT))}" '
            f'w:h="{max(200, round(spec.size * 1.6 * PT))}" w:x="{round(x * PT)}" '
            f'w:y="{round(y * PT)}" w:hRule="atLeast" w:wrap="none" '
            'w:vAnchor="page" w:hAnchor="page"/>')
    before = round(spec.space_before * PT)
    line = round(max(spec.leading, spec.size * 1.2) * PT)
    parts.append(f'<w:spacing w:before="{before}" w:after="0" w:line="{line}" '
                 'w:lineRule="atLeast"/>')
    if spec.indent_left:
        parts.append(f'<w:ind w:left="{round(spec.indent_left * PT)}"/>')
    parts.append(f'<w:jc w:val="{spec.align}"/>')
    if spec.heading:
        parts.append(f'<w:outlineLvl w:val="{min(max(spec.heading, 1), 3) - 1}"/>')
    return f"<w:pPr>{''.join(parts)}</w:pPr>"


def _para_xml(text: str, spec: _ParaSpec, runs: Optional[list[tuple[str, bool]]] = None,
              mark_masks: bool = False) -> str:
    if runs and mark_masks:
        body = "".join(
            _text_runs(piece, _rpr(spec.size, spec.bold, spec.italic, bool(spec.heading),
                                   masked))
            for piece, masked in runs)
    else:
        body = _text_runs(text, _rpr(spec.size, spec.bold, spec.italic, bool(spec.heading)))
    return f"<w:p>{_ppr(spec)}{body}</w:p>"


def _sect_pr(page: pl.Page) -> str:
    """一页一个节：页面尺寸 / 页边距照抄原稿，分节符天然形成原来的分页。"""

    return (
        "<w:sectPr>"
        '<w:type w:val="nextPage"/>'
        f'<w:pgSz w:w="{round(page.width * PT)}" w:h="{round(page.height * PT)}"/>'
        f'<w:pgMar w:top="{round(page.margin_top * PT)}" '
        f'w:right="{round(page.margin_right * PT)}" '
        f'w:bottom="{round(page.margin_bottom * PT)}" '
        f'w:left="{round(page.margin_left * PT)}" w:header="720" w:footer="720" '
        'w:gutter="0"/>'
        '<w:cols w:space="720"/><w:docGrid w:linePitch="312"/>'
        "</w:sectPr>")


def _table_xml(table: pl.Table, absolute: bool = False) -> str:
    cols = len(table.widths) or 1
    widths = list(table.widths) or [200.0] * cols
    grid = "".join(f'<w:gridCol w:w="{max(200, round(w * PT))}"/>' for w in widths)
    tblpr: list[str] = []
    if absolute:
        tblpr.append(f'<w:tblpPr w:leftFromText="0" w:rightFromText="0" '
                     f'w:topFromText="0" w:bottomFromText="0" w:vertAnchor="page" '
                     f'w:horzAnchor="page" w:tblpX="{round(table.x * PT)}" '
                     f'w:tblpY="{round(table.y * PT)}"/>')
    tblpr.append(f'<w:tblW w:w="{round(sum(widths) * PT)}" w:type="dxa"/>')
    if not absolute and table.indent_left > 1:
        tblpr.append(f'<w:tblInd w:w="{round(table.indent_left * PT)}" w:type="dxa"/>')
    tblpr.append("<w:tblBorders>" + "".join(
        '<w:{0} w:val="single" w:sz="4" w:space="0" w:color="595959"/>'.format(name)
        for name in ("top", "left", "bottom", "right", "insideH", "insideV"))
        + "</w:tblBorders>")
    tblpr.append('<w:tblLayout w:type="fixed"/>')
    tblpr.append('<w:tblCellMar><w:top w:w="28" w:type="dxa"/>'
                 '<w:left w:w="57" w:type="dxa"/><w:bottom w:w="28" w:type="dxa"/>'
                 '<w:right w:w="57" w:type="dxa"/></w:tblCellMar>')
    rows: list[str] = []
    for r_index, row in enumerate(table.rows):
        header = bool(table.header) and r_index == 0
        cells: list[str] = []
        for c_index in range(cols):
            value = row[c_index] if c_index < len(row) else ""
            body = "".join(
                _para_xml(part, _ParaSpec(size=table.size, bold=header,
                                          align="center" if header else "left"))
                for part in value.split("\n"))
            cells.append(
                f'<w:tc><w:tcPr><w:tcW w:w="{max(200, round(widths[c_index] * PT))}" '
                f'w:type="dxa"/><w:vAlign w:val="center"/></w:tcPr>{body}</w:tc>')
        rows.append(f"<w:tr><w:trPr><w:cantSplit/></w:trPr>{''.join(cells)}</w:tr>")
    return (f"<w:tbl><w:tblPr>{''.join(tblpr)}</w:tblPr><w:tblGrid>{grid}</w:tblGrid>"
            f"{''.join(rows)}</w:tbl>")


def _pic_body(rid: str, index: int, name: str, cx: int, cy: int) -> str:
    return ('<a:graphic><a:graphicData uri="%s"><pic:pic><pic:nvPicPr>'
            '<pic:cNvPr id="%d" name="%s"/><pic:cNvPicPr/></pic:nvPicPr>'
            '<pic:blipFill><a:blip r:embed="%s"/><a:stretch><a:fillRect/>'
            '</a:stretch></pic:blipFill><pic:spPr><a:xfrm><a:off x="0" y="0"/>'
            '<a:ext cx="%d" cy="%d"/></a:xfrm><a:prstGeom prst="rect"><a:avLst/>'
            '</a:prstGeom></pic:spPr></pic:pic></a:graphicData></a:graphic>'
            % (_PIC_URI, index, _esc(name), rid, cx, cy))


def _inline_image(rid: str, index: int, width_pt: float, height_pt: float,
                  content_w: float, name: str) -> str:
    scale = min(1.0, content_w / width_pt) if width_pt > 0 else 1.0
    cx, cy = int(width_pt * scale * EMU), int(height_pt * scale * EMU)
    return ('<w:p><w:pPr><w:spacing w:before="0" w:after="0" w:line="240" '
            'w:lineRule="auto"/><w:jc w:val="center"/></w:pPr>'
            '<w:r><w:drawing><wp:inline distT="0" distB="0" distL="0" distR="0">'
            f'<wp:extent cx="{cx}" cy="{cy}"/><wp:docPr id="{index}" name="{_esc(name)}"/>'
            '<wp:cNvGraphicFramePr><a:graphicFrameLocks noChangeAspect="1"/>'
            f'</wp:cNvGraphicFramePr>{_pic_body(rid, index, name, cx, cy)}'
            "</wp:inline></w:drawing></w:r></w:p>")


def _anchor_image(rid: str, index: int, width_pt: float, height_pt: float,
                  x: float, y: float, name: str) -> str:
    cx, cy = int(width_pt * EMU), int(height_pt * EMU)
    return ('<w:p><w:pPr><w:spacing w:before="0" w:after="0" w:line="240" '
            'w:lineRule="auto"/></w:pPr><w:r><w:drawing>'
            '<wp:anchor distT="0" distB="0" distL="0" distR="0" simplePos="0" '
            'relativeHeight="2" behindDoc="0" locked="0" layoutInCell="1" allowOverlap="1">'
            '<wp:simplePos x="0" y="0"/>'
            f'<wp:positionH relativeFrom="page"><wp:posOffset>{int(x * EMU)}'
            '</wp:posOffset></wp:positionH>'
            f'<wp:positionV relativeFrom="page"><wp:posOffset>{int(y * EMU)}'
            '</wp:posOffset></wp:positionV>'
            f'<wp:extent cx="{cx}" cy="{cy}"/>'
            '<wp:effectExtent l="0" t="0" r="0" b="0"/><wp:wrapNone/>'
            f'<wp:docPr id="{index}" name="{_esc(name)}"/>'
            '<wp:cNvGraphicFramePr><a:graphicFrameLocks noChangeAspect="1"/>'
            f'</wp:cNvGraphicFramePr>{_pic_body(rid, index, name, cx, cy)}'
            "</wp:anchor></w:drawing></w:r></w:p>")


def write_docx(doc: pl.LayoutDoc, out_path: Path, *, mode: str = "flow",
               mark_masks: bool = False, title: str = "") -> Path:
    """把版面模型写成 .docx。``mode`` 支持 ``flow`` / ``absolute``。"""

    out_path = Path(out_path).expanduser()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    has_lines = any(para.lines for page in doc.pages for para in page.items
                    if isinstance(para, pl.Para))
    absolute = mode == "absolute" and has_lines

    media: list[tuple[str, str, bytes]] = []       # (rId, 文件名, 数据)

    def add_media(data: bytes, ext: str) -> str:
        name = f"image{len(media) + 1}.{'jpg' if ext == 'jpg' else 'png'}"
        rid = f"rId{100 + len(media)}"
        media.append((rid, name, data))
        return rid

    body: list[str] = []
    index = 0
    for page_index, page in enumerate(doc.pages):
        content_w = page.width - page.margin_left - page.margin_right
        for item in page.items:
            if isinstance(item, pl.Para):
                if absolute and item.lines:
                    for line in item.lines:
                        body.append(_para_xml(line.text, _ParaSpec(
                            size=line.size, bold=line.bold or item.kind == "heading",
                            italic=line.italic,
                            frame=(line.x, line.y, line.width + 10.0))))
                else:
                    body.append(_para_xml(
                        item.text,
                        _ParaSpec(size=item.size, bold=item.bold, italic=item.italic,
                                  align=item.align, indent_left=item.indent_left,
                                  space_before=item.space_before, leading=item.leading,
                                  heading=item.level if item.kind == "heading" else 0),
                        item.runs or None, mark_masks))
            elif isinstance(item, pl.Table):
                body.append(_table_xml(item, absolute))
                body.append(_para_xml("", _ParaSpec(size=6)))
            elif isinstance(item, pl.Image):
                index += 1
                rid = add_media(item.data, item.ext)
                name = f"image{index}.{'jpg' if item.ext == 'jpg' else 'png'}"
                body.append(_anchor_image(rid, index, item.width, item.height,
                                          item.x, item.y, name) if absolute else
                            _inline_image(rid, index, item.width, item.height,
                                          content_w, name))
        if page_index < len(doc.pages) - 1:
            body.append(f"<w:p><w:pPr>{_sect_pr(page)}</w:pPr></w:p>")
    last = doc.pages[-1] if doc.pages else pl.Page()
    document = (f"{_XMLEAD}<w:document {_WNS} {_RNS} {_WPNS}><w:body>"
                + "".join(body) + _sect_pr(last) + "</w:body></w:document>")
    core = (_XMLEAD + '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/'
            'package/2006/metadata/core-properties" '
            'xmlns:dc="http://purl.org/dc/elements/1.1/">'
            f"<dc:title>{_esc(title or out_path.stem)}</dc:title>"
            "<dc:creator>AI 平台 Demo</dc:creator></cp:coreProperties>")
    app = (_XMLEAD + '<Properties xmlns="http://schemas.openxmlformats.org/'
           'officeDocument/2006/extended-properties">'
           "<Application>AI 平台 Demo</Application></Properties>")
    rels = (_XMLEAD + '<Relationships xmlns="http://schemas.openxmlformats.org/package/'
            '2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/'
            'officeDocument/2006/relationships/styles" Target="styles.xml"/>'
            + "".join(
                f'<Relationship Id="{rid}" Type="http://schemas.openxmlformats.org/'
                f'officeDocument/2006/relationships/image" Target="media/{name}"/>'
                for rid, name, _data in media)
            + "</Relationships>")
    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", _CONTENT_TYPES)
        zf.writestr("_rels/.rels", _RELS)
        zf.writestr("word/document.xml", document)
        zf.writestr("word/styles.xml", _STYLES)
        zf.writestr("word/_rels/document.xml.rels", rels)
        for _rid, name, data in media:
            zf.writestr(f"word/media/{name}", data)
        zf.writestr("docProps/core.xml", core)
        zf.writestr("docProps/app.xml", app)
    return out_path


# --------------------------------------------------------------------------- #
# 转换编排：选路径 → 脱敏 → 导出
# --------------------------------------------------------------------------- #


class DesensError(Exception):
    """能直接显示给用户的原因（文件格式不支持 / 缺依赖 / OCR 不可用 …）。"""


ENGINE_LABELS = {
    "pdf-layout": "本地版式解析（pdfminer 逐行坐标）",
    "ocr-markdown": "OCR 结构化提取（PP-StructureV3 输出）",
    "text": "文本结构还原",
    "office-text": "Word / Excel / PPT 结构还原",
}

PREVIEW_PAGES = 8          # 预览最多渲染这么多页，避免几十页的文档把页面撑爆


def _is_pdf(name: str, data: bytes) -> bool:
    return Path(name).suffix.lower() == ".pdf" or data[:4] == b"%PDF"


def _is_image(name: str, data: bytes) -> bool:
    from . import ocr

    return (Path(name).suffix.lower() in ocr.IMAGE_EXTS
            or data[:8] == b"\x89PNG\r\n\x1a\n"
            or data[:3] == b"\xff\xd8\xff"
            or data[:2] == b"BM")


def build_layout(name: str, data: bytes, *, force_ocr: bool = False,
                 use_cache: bool = True, max_pages: int = 50
                 ) -> tuple[pl.LayoutDoc, list[str]]:
    """选一条路径把文件变成版面模型，返回 (模型, 说明)。

    数字版 PDF 优先走坐标解析；扫不出可用文字（扫描件、图片 PDF）或用户勾了「强制
    走 OCR」才转内网 OCR，拿结构化 Markdown 按结构还原。
    """

    from . import documents, ocr

    notes: list[str] = []
    if _is_pdf(name, data) and not force_ocr:
        doc = None
        try:
            doc = pl.from_pdf(name, data, max_pages=max_pages)
        except pl.LayoutUnavailable as exc:
            notes.append(f"本地按坐标解析不可用：{exc}")
        if doc is not None:
            text = doc.plain_text()
            quality = documents.text_quality(text)
            plausible, why = documents.text_plausibility(text, doc.stats["pages"])
            if len(text.strip()) >= 40 and quality.get("readable") and plausible:
                return doc, notes
            notes.append("本地文字层不可用（"
                         f"{quality.get('reason') or why or '内容过少'}），改走 OCR 重构版式。")

    if _is_pdf(name, data) or _is_image(name, data):
        if not ocr.enabled():
            raise DesensError(
                "这份文件本地没有可用文字层，需要 OCR：请先在 .env 里配置 COMPS_OCR_URL "
                "并启动 Windows 侧 OCR 服务；数字版 PDF 不需要 OCR，可直接转换。")
        result = ocr.ocr_bytes(name, data, use_cache=use_cache)
        if not result.ok:
            raise DesensError(f"OCR 失败：{result.error}")
        doc = pl.from_markdown(result.text, name=name, engine="ocr-markdown")
        notes.insert(0, f"OCR：{result.engine or '?'} · {result.pages} 页 · "
                        f"{result.elapsed:.1f}s" + ("（命中缓存）" if result.cached else ""))
        notes.extend(doc.notes)
        return doc, notes

    raw = documents._read_document_raw(name, data)      # noqa: SLF001 - 与材料解读共用
    if not raw.text.strip():
        raise DesensError(raw.note or f"没能从 {Path(name).suffix or '这个文件'} 里读出文字。")
    engine = "office-text" if Path(name).suffix.lower() in documents.OOXML_EXTS else "text"
    doc = pl.from_text(raw.text, name=name, engine=engine)
    notes.append(f"{Path(name).suffix.lstrip('.') or '文本'} 本来就没有版式坐标，按结构还原。")
    return doc, notes


def convert(name: str, data: bytes, out_dir: Path, *, mode: str = "flow",
            rule_ids: Optional[list[str]] = None, keywords: Optional[list[str]] = None,
            style: str = "token", mark_masks: bool = False, force_ocr: bool = False,
            use_cache: bool = True, max_pages: int = 50) -> dict:
    """一步到位：文件 → 版面模型 → （可选）脱敏 → .docx + 预览数据。"""

    notes: list[str] = []
    doc, notes = build_layout(name, data, force_ocr=force_ocr, use_cache=use_cache,
                              max_pages=max_pages)
    report = redact(doc, list(rule_ids or []), list(keywords or []), style=style)
    if report["enabled"] and report["total"] == 0:
        notes.append("勾了脱敏规则，但这份文件里没有命中任何内容。")

    resolved = "absolute" if mode == "absolute" else "flow"
    if resolved == "absolute" and not any(p.lines for page in doc.pages
                                          for p in page.items if isinstance(p, pl.Para)):
        resolved = "flow"
        notes.append("这份文件没有逐行坐标（不是数字版 PDF），已按流式排版导出。")

    stem = re.sub(r"[\\/:*?\"<>|]+", "_", Path(name).stem).strip() or "document"
    out_path = Path(out_dir) / f"{stem}.docx"
    write_docx(doc, out_path, mode=resolved, mark_masks=mark_masks, title=Path(name).stem)
    stats = doc.stats
    preview_doc = pl.LayoutDoc(pages=doc.pages[:PREVIEW_PAGES], engine=doc.engine,
                               source_name=doc.source_name)
    if stats["pages"] > PREVIEW_PAGES:
        notes.append(f"预览只渲染了前 {PREVIEW_PAGES} 页，Word 文件包含全部 {stats['pages']} 页。")
    return {
        "ok": True,
        "name": name,
        "engine": doc.engine,
        "engine_label": ENGINE_LABELS.get(doc.engine, doc.engine),
        "by_coordinates": doc.engine == "pdf-layout",
        "mode": resolved,
        "stats": stats,
        "notes": notes,
        "docx": {"path": str(out_path), "name": out_path.name,
                 "bytes": out_path.stat().st_size if out_path.exists() else 0},
        "preview_html": pl.preview_html(preview_doc),
        "preview_pages": min(stats["pages"], PREVIEW_PAGES),
        "outline": pl.outline(doc)[:200],
        "redactions": report,
    }


def options() -> dict:
    """页面初始化需要的选项（规则只在后端定义，前端照着渲染）。"""

    from . import ocr

    return {
        "rules": rules_meta(),
        "styles": [
            {"id": "token", "title": "打标签", "note": "直接替换成 [手机号] / [邮箱] 这样的标记"},
            {"id": "partial", "title": "保留头尾", "note": "如 138****5678、zhang***@example.com"},
        ],
        "modes": [
            {"id": "flow", "title": "流式排版（推荐）",
             "note": "段落 + 真表格，保持原页边距 / 字号 / 对齐，改起来顺手"},
            {"id": "absolute", "title": "绝对定位（逐行贴合）",
             "note": "每行文字按原坐标浮动摆放，最像原稿，但编辑体验偏硬"},
        ],
        "ocr": {
            "configured": ocr.enabled(),
            "url": ocr._config()["url"],                 # noqa: SLF001 - 与 OCR 页共用配置
            "pdfminer": pl.pdfminer_available(),
        },
    }
