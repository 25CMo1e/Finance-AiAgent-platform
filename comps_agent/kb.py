"""本地知识库：文档解析 → 表格键值化 → 分块 → SQLite FTS5 + 本地向量混合检索。

设计要点（对应 KB_DESIGN.md 的 P1/P2/P3）：

1. **零依赖**：只用标准库（sqlite3 / zipfile / csv / re / hashlib）。
2. **中文可用**：FTS5 原生的 unicode61 与 trigram 对中文都不友好（两字查询 0 命中），
   因此入库前做「单字 + 二元组」切分，查询侧同样切分（实测两字中文/中英混合全命中）。
3. **表格键值化**：表格行转成 ``表=xx | 公司=xx | 指标=xx | 数值=xx`` 的行文本，
   否则「去年营收多少」这类问题必漏。
4. **增量更新**：按文件 sha256 哈希比对，未变跳过、变了重编、删了清理。
5. **向量（P3）**：向量由 ``embedding.py`` 生成——默认调用内网 Qwen3-Embedding 网关，
   ``KB_EMBEDDING_BASE_URL`` 留空时回退本地 sentence-transformers；与 chunk 用稳定的内容寻址 id（``chunks.chunk_id``）
   关联，存在各自分类的 ``kb/projects/<分类>/index.db``；BM25 与向量用 RRF 融合，不做
   「BM25 分值 + 余弦相似度」这种量纲不一致的相加。
6. **数据边界**：调用方（tools.py）把 kb_index / kb_search 标为 internal，
   检索结果只允许进本地或配置好的内网模型。

向量相关的表/字段：

* ``chunks.chunk_id``：``sha256(kind + section + text)``；内容没变则 id 不变
  （文件改了但某块没变 → 直接复用已有向量，不重算）。
* ``chunk_vectors(chunk_id PK, doc_id, model_key, dim, vec BLOB, ...)``：``vec`` 是
  L2 归一化后的 float32 原始字节；``model_key`` 把模型与配置绑在向量行上，
  换模型/换切块配置后旧向量不会被当作新模型的向量使用。
* ``embedding_meta(key, value)``：模型、维度、索引版本、上次运行结果与错误。
"""

from __future__ import annotations

import csv
import bz2
import datetime as dt
import gzip
import html as html_lib
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tarfile
import time
import zipfile
import lzma
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Iterable, Optional

from . import documents, embedding, table_index, table_query

SUPPORTED_EXTS = set(documents.SUPPORTED_EXTS)
ARCHIVE_EXTS = {
    ".zip", ".tar", ".tgz", ".gz", ".bz2", ".xz",
    ".tbz2", ".txz", ".7z", ".rar",
}
EXTRACTED_DIRNAME = "extracted"

DEFAULT_KB_DIR = Path(__file__).resolve().parent.parent / "kb"
CHUNK_SIZE = 900        # 每块目标字符数
CHUNK_OVERLAP = 120     # 相邻块重叠，避免切断句子

# 解析行为发生变化时必须递增。文件字节没变，但已入库的旧文本仍含旧语义，
# 需要依靠该指纹触发重新解析；不能只依赖文件哈希。
PARSER_VERSION = "parse-v11-docx-structured"

# 分类（项目）知识库：每个分类一个独立目录，各自一套 index.db + materials/
#   kb/projects/<分类>/index.db
#   kb/projects/<分类>/materials/<原始文件>
#   kb/projects/<分类>/name.txt      ← 分类显示名（目录名做了文件系统转义）
PROJECTS_DIRNAME = "projects"
MATERIALS_DIRNAME = "materials"
UNCATEGORIZED = "未分类"

_CJK = r"\u4e00-\u9fff"
_CJK_RUN = re.compile(f"[{_CJK}]+")
_TOKEN_RUN = re.compile(f"[{_CJK}]+|[A-Za-z0-9_.%\\-]+")



# --------------------------------------------------------------------------- #
# 归一化与切分
# --------------------------------------------------------------------------- #

# 同义词：索引与查询两侧都做，解决「营收 / 收入」这类同义表述
_SYNONYMS = {
    "营收": "收入", "营业额": "收入", "总营收": "收入", "营业收入": "收入",
    "净利": "净利润", "盈利": "利润", "毛利": "毛利",
    "同比增速": "增速", "增长率": "增速", "涨幅": "增速",
    "毛利率": "毛利率", "净利率": "净利率",
    "雇员": "员工", "员工人数": "员工", "人数": "员工",
}

# 相对时间词：查询侧会按当前年份展开（去年→2025），文档里通常写具体年份
_RELATIVE_YEARS = {
    "去年": -1, "上年": -1, "上一年": -1, "上一财年": -1, "上个财年": -1, "前一年": -1,
    "今年": 0, "本财年": 0, "当年": 0, "本年度": 0,
    "明年": 1, "下一年": 1,
}


def normalize(text: str, *, expand_years: bool = False, now_year: Optional[int] = None) -> str:
    """同义词替换（+ 可选把「去年/今年」展开成具体年份）。"""

    out = text or ""
    for src, dst in _SYNONYMS.items():
        out = out.replace(src, dst)
    # 业务问题里常见「24年」「25年」；统一成四位年份，避免与原文的 2024/2025 对不上。
    out = re.sub(r"(?<!\d)(\d{2})\s*年",
                 lambda m: f"{2000 + int(m.group(1))}年"
                 if int(m.group(1)) < 50 else f"{1900 + int(m.group(1))}年",
                 out)
    if expand_years:
        year = now_year or time.localtime().tm_year
        for word, offset in _RELATIVE_YEARS.items():
            out = out.replace(word, f"{year + offset}")
    return out


def segment(text: str) -> str:
    """中文单字 + 二元组、英文数字原样小写——FTS5 之前必须做的切分。"""

    tokens: list[str] = []
    for chunk in _TOKEN_RUN.findall(text or ""):
        if _CJK_RUN.fullmatch(chunk):
            tokens.extend(chunk)
            tokens.extend(chunk[i:i + 2] for i in range(len(chunk) - 1))
        else:
            tokens.append(chunk.lower())
    return " ".join(tokens)


def _seg_for_index(text: str) -> str:
    return segment(normalize(text))


def _seg_for_query(query: str) -> str:
    return segment(normalize(query, expand_years=True))


def _int_env(name: str, default: int) -> int:
    raw = os.environ.get(name, "")
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def _float_env(name: str, default: float) -> float:
    raw = os.environ.get(name, "")
    try:
        return float(str(raw).strip())
    except (TypeError, ValueError):
        return default


def retrieval_config() -> dict:
    """混合检索参数（集中管理，全部可用环境变量覆盖）。

    KB_BM25_TOP_K          每路 BM25 召回条数（默认 20）
    KB_VECTOR_TOP_K        每路向量召回条数（默认 20）
    KB_RRF_K               RRF 平滑常数（默认 60）
    KB_EXACT_MATCH_BONUS   原文精确命中的额外加权（默认 0，需实验验证后才开）
    """

    cfg = embedding.config()  # 顺带把 .env 里的 KB_* 键读进环境
    return {
        "bm25_top_k": _int_env("KB_BM25_TOP_K", 20),
        "vector_top_k": _int_env("KB_VECTOR_TOP_K", 20),
        "rrf_k": _int_env("KB_RRF_K", 60),
        "exact_bonus": _float_env("KB_EXACT_MATCH_BONUS", 0.0),
        "bm25_weight": _float_env("KB_RRF_BM25_WEIGHT", 1.0),
        # BM25 走"放宽匹配(OR)"时的权重系数：没有精确命中时，这一路的排名本身就不可信，
        # 不该和向量第 1 名同权（实测：会因此把完全无关的段落排到引用第 1 条）。
        # 默认 0.5：实测 0.3~0.9 区间内标注集指标完全一致（关键词 MRR 0.90 / 语义 0.92），
        # 而真实库上"问库里没有的内容时"不再把无关段落排到第 1（见 KB_DESIGN 9.7）。
        "bm25_or_weight": _float_env("KB_RRF_BM25_OR_WEIGHT", 0.5),
        "min_score": _float_env("KB_VECTOR_MIN_SCORE", 0.0),
        "embedding": cfg,
    }


# --------------------------------------------------------------------------- #
# 文档解析：正文 + 表格键值化
# --------------------------------------------------------------------------- #


@dataclass
class Chunk:
    section: str = ""
    kind: str = "text"           # text / table
    text: str = ""


@dataclass
class TableBlock:
    """一张表及其可用于检索的语义元数据。"""

    name: str
    rows: list[list[str]]
    sheet: str = ""
    report_type: str = ""
    period: str = ""


_REPORT_TYPES = ("资产负债表", "利润表", "现金流量表")
_CN_PERIOD_RE = re.compile(
    r"(?<!\d)(\d{2}|\d{4})\s*年"
    r"(?:\s*(\d{1,2})\s*月)?"
    r"(?:\s*(\d{1,2})\s*日?)?"
)
_ISO_PERIOD_RE = re.compile(
    r"(?<!\d)(20\d{2})[-/.](\d{1,2})(?:[-/.](\d{1,2}))?"
)
_YEAR_END_RE = re.compile(r"(?<!\d)(\d{2})\s*年末")


def _period_label(year: str, month: str = "", day: str = "") -> str:
    if len(year) == 2:
        number = int(year)
        year = str(2000 + number if number < 50 else 1900 + number)
    value = f"{int(year):04d}"
    if month:
        value += f"-{int(month):02d}"
        if day:
            value += f"-{int(day):02d}"
    return value


def query_periods(text: str) -> list[str]:
    """提取问题里的报表期间，保留出现顺序并把两位年份归一化。"""

    found: list[tuple[int, str]] = []
    for match in _CN_PERIOD_RE.finditer(text or ""):
        found.append((match.start(), _period_label(
            match.group(1), match.group(2) or "", match.group(3) or "")))
    for match in _ISO_PERIOD_RE.finditer(text or ""):
        found.append((match.start(), _period_label(
            match.group(1), match.group(2), match.group(3) or "")))
    for match in _YEAR_END_RE.finditer(text or ""):
        found.append((match.start(), _period_label(match.group(1), "12", "31")))
    out: list[str] = []
    for _position, period in sorted(found):
        if period not in out:
            out.append(period)
    return [
        period for period in out
        if not any(
            other != period
            and (other.startswith(period + "-") or period.startswith(other + "-"))
            and len(other) > len(period)
            for other in out
        )
    ]


def strip_periods(text: str) -> str:
    """去掉期间表达，便于按期间拆成独立的子查询。"""

    value = _CN_PERIOD_RE.sub(" ", text or "")
    value = _ISO_PERIOD_RE.sub(" ", value)
    value = _YEAR_END_RE.sub(" ", value)
    return re.sub(r"\s+", " ", value).strip(" ，。；,;")


def query_report_types(text: str) -> list[str]:
    """只识别问题显式点名的报表类型，不从科目名反推报表类型。

    报表类型是入库时根据工作表名、表头和科目结构标注的数据元信息；查询侧若用
    「货币资金」「净利润」等词表去猜，会把某几个问题固化成规则，换一种说法就失效。
    泛称「财务报表 / 三张表」可以明确映射到三张主表，这是报表集合本身的语义。
    """

    value = re.sub(r"\s+", "", text or "")
    aliases = {
        "资产负债表": ("资产负债表",),
        "利润表": ("利润表", "损益表"),
        "现金流量表": ("现金流量表", "现金流表"),
    }
    explicit = [
        name for name in _REPORT_TYPES
        if any(alias in value for alias in aliases[name])
    ]
    if explicit:
        return explicit
    if any(word in value for word in (
            "财务报表", "全部报表", "完整报表", "所有报表",
            "三张表", "三大表", "三张报表", "三大报表")):
        return list(_REPORT_TYPES)
    return []


def _infer_report_type(text: str) -> str:
    value = re.sub(r"\s+", "", text or "")
    if "资产负债表" in value or ("流动资产" in value and "流动负债" in value):
        return "资产负债表"
    if "现金流量表" in value or "经营活动产生的现金流量" in value:
        return "现金流量表"
    if "利润表" in value or "营业收入" in value or "营业成本" in value:
        return "利润表"
    return ""


def _period_from_values(values: Iterable[str]) -> str:
    candidates: list[str] = []
    for value in values:
        candidates.extend(query_periods(str(value or "")))
    if not candidates:
        return ""
    return max(candidates, key=lambda item: (item.count("-"), len(item)))


_MISSING_MARK = "（缺失，不是0）"
_DASH_ZERO_TOKENS = {"-", "--", "—", "——", "–", "－", "‐", "‑", "‒"}
_MISSING_TOKENS = {
    "", "/", "\\", "n/a", "na", "null",
    "不适用", "未提供", "未填", "未列示", "缺失",
}
_VALUE_HEADER_TOKENS = (
    "余额", "金额", "累计", "本期", "上期", "期初", "期末", "数量", "占比",
    "比例", "比率", "收益率", "价格", "成本", "收入", "利润", "现金流",
    "资产", "负债", "权益", "投资额", "估值", "市值", "注册资本",
)


def _is_dash_zero_cell(value: str) -> bool:
    """财务金额栏的横线是零值写法；横线不是缺失。"""

    return (value or "").strip().casefold() in _DASH_ZERO_TOKENS


def _is_missing_cell(value: str) -> bool:
    return (value or "").strip().casefold() in _MISSING_TOKENS


def _is_value_header(header: str) -> bool:
    compact = re.sub(r"\s+", "", header or "")
    return any(token in compact for token in _VALUE_HEADER_TOKENS)


def _kv_lines(name: str, rows: list[list[str]], sheet: str = "",
              report_type: str = "", period: str = "") -> list[str]:
    """表格 → 键值行文本（表头作为键）。"""

    lines: list[str] = []
    if not rows:
        return lines
    header = [c.strip() for c in rows[0]]
    for index, row in enumerate(rows[1:], start=2):
        pairs = []
        for col, value in enumerate(row):
            value = (value or "").strip()
            key = header[col] if col < len(header) and header[col] else f"列{col + 1}"
            if _is_dash_zero_cell(value):
                pairs.append(f"{key}=0.00" if _is_value_header(key)
                             else f"{key}={value}")
                continue
            if _is_missing_cell(value):
                if _is_value_header(key):
                    pairs.append(f"{key}={_MISSING_MARK}")
                continue
            pairs.append(f"{key}={value}")
        if pairs:
            prefix = f"表={name} "
            if report_type:
                prefix += f"报表类型={report_type} "
            if period:
                prefix += f"报表日期={period} "
            prefix += f"页签={sheet} " if sheet else ""
            lines.append(f"{prefix}行={index} " + " | ".join(pairs))
    return lines


def _docx_tables(data: bytes) -> list[TableBlock]:
    """从 .docx 里提取表格（w:tbl → w:tr → w:tc）。"""

    out: list[TableBlock] = []
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
        xml = zf.read("word/document.xml").decode("utf-8", "ignore")
    except (zipfile.BadZipFile, KeyError):
        return out
    for t_index, table_xml in enumerate(re.findall(r"<w:tbl\b.*?</w:tbl>", xml, re.S), start=1):
        rows: list[list[str]] = []
        for row_xml in re.findall(r"<w:tr\b.*?</w:tr>", table_xml, re.S):
            cells = [
                " ".join(documents._xml_runs(cell, "w:t")).strip()  # noqa: SLF001
                for cell in re.findall(r"<w:tc\b.*?</w:tc>", row_xml, re.S)
            ]
            if any(cells):
                rows.append(cells)
        if rows:
            raw_name = f"表格{t_index}"
            report_type = _infer_report_type(
                " ".join(cell for row in rows[:3] for cell in row))
            out.append(TableBlock(
                name=report_type or raw_name,
                rows=rows,
                sheet=raw_name,
                report_type=report_type,
            ))
    return out


_EXCEL_DATE_FORMAT_IDS = set(range(14, 23)) | set(range(27, 37)) | {45, 46, 47}
_EXCEL_BUILTIN_FORMATS = {
    1: "0",
    2: "0.00",
    3: "#,##0",
    4: "#,##0.00",
    9: "0%",
    10: "0.00%",
    11: "0.00E+00",
    37: "#,##0;(#,##0)",
    38: "#,##0;[Red](#,##0)",
    39: "#,##0.00;(#,##0.00)",
    40: "#,##0.00;[Red](#,##0.00)",
}


def _excel_number(value: str, fmt: str) -> str:
    """按 Excel 正数段格式生成展示值，主要用于百分比和固定小数位。"""

    section = (fmt or "").split(";", 1)[0]
    section = re.sub(r'"[^"]*"', "", section)
    section = re.sub(r"\[[^\]]*\]", "", section)
    section = re.sub(r"[_*].", "", section)
    section = re.sub(r"[_*]+$", "", section).replace("\\", "").strip()
    if not section:
        return value
    decimal_match = re.search(r"\.([0#]+)", section)
    if not decimal_match and "@" in section:
        return value
    decimals = len(decimal_match.group(1)) if decimal_match else 0
    try:
        number = Decimal(value)
    except (InvalidOperation, ValueError):
        return value
    percent = "%" in section
    if percent:
        number *= 100
    if number == 0:
        number = abs(number)
    try:
        formatted = f"{number:,.{decimals}f}" if "," in section else f"{number:.{decimals}f}"
    except (ValueError, InvalidOperation):
        return value
    return formatted + ("%" if percent else "")


def _excel_date(value: str, fmt: str) -> str:
    """把 Excel 日期序列号还原成可读日期；``fmt`` 是自定义日期格式代码。"""

    try:
        serial = float(value)
    except (TypeError, ValueError):
        return value
    moment = dt.datetime(1899, 12, 30) + dt.timedelta(days=serial)
    code = re.sub(r'"[^"]*"', "", fmt or "")
    code = re.sub(r"\\.", "", code)
    if re.search(r"[hHsS]", code):
        return moment.strftime("%Y-%m-%d %H:%M:%S")
    return moment.strftime("%Y-%m-%d")


def _xlsx_styles(zf: zipfile.ZipFile) -> list[tuple[bool, str]]:
    """返回 ``cellXfs`` 下标 → ``(是否日期, 自定义格式代码)``。"""

    try:
        xml = zf.read("xl/styles.xml").decode("utf-8", "ignore")
    except KeyError:
        return []
    custom: dict[int, str] = {}
    for attrs in re.findall(r"<numFmt\b[^>]*/?>", xml):
        id_match = re.search(r'numFmtId="(\d+)"', attrs)
        code_match = re.search(r'formatCode="([^"]*)"', attrs)
        if id_match and code_match:
            custom[int(id_match.group(1))] = html_lib.unescape(code_match.group(1))
    cell_xfs = re.search(r"<cellXfs\b.*?</cellXfs>", xml, re.S)
    if not cell_xfs:
        return []
    out: list[tuple[bool, str]] = []
    for attrs in re.findall(r"<xf\b[^>]*", cell_xfs.group(0)):
        id_match = re.search(r'numFmtId="(\d+)"', attrs)
        fmt_id = int(id_match.group(1)) if id_match else 0
        code = custom.get(fmt_id, _EXCEL_BUILTIN_FORMATS.get(fmt_id, ""))
        date_like = fmt_id in _EXCEL_DATE_FORMAT_IDS
        if code:
            probe = re.sub(r'"[^"]*"', "", code)
            probe = re.sub(r"\\.", "", probe)
            probe = re.sub(r"\[[^\]]*\]", "", probe)
            date_like = date_like or bool(re.search(r"[yYmMdDhHsS]", probe))
        out.append((date_like, code))
    return out


def _xlsx_column(ref: str) -> int:
    """``AB12`` → 从 1 开始的列号。"""

    letters = re.match(r"([A-Z]+)", ref.upper())
    if not letters:
        return 0
    value = 0
    for char in letters.group(1):
        value = value * 26 + ord(char) - ord("A") + 1
    return value


def _xlsx_cell_value(cell: str, shared: list[str],
                     styles: list[tuple[bool, str]]) -> str:
    inline = documents._xml_runs(cell, "t")  # noqa: SLF001
    if inline:
        return " ".join(inline).strip()
    values = documents._xml_runs(cell, "v")  # noqa: SLF001
    if not values:
        return ""
    value = values[0].strip()
    if re.search(r't="s"', cell) and value.isdigit() and int(value) < len(shared):
        return shared[int(value)]
    style_match = re.search(r'\bs="(\d+)"', cell)
    if style_match and int(style_match.group(1)) < len(styles):
        is_date, fmt = styles[int(style_match.group(1))]
        if is_date:
            return _excel_date(value, fmt)
        if fmt:
            return _excel_number(value, fmt)
    return value


def _xlsx_header_index(rows: list[tuple[int, dict[int, str]]]) -> int:
    """在标题/备注之后的少量行里，选文本字段最多的一行作为表头。"""

    best_index = 0
    best_score = (-1, -1, -1)
    for index, (row_number, cells) in enumerate(rows[:20]):
        values = [value for value in cells.values() if value]
        text_values = sum(
            1 for value in values
            if re.search(r"[A-Za-z\u4e00-\u9fff]", value)
        )
        score = (text_values, len(values), -row_number)
        if score > best_score:
            best_index, best_score = index, score
    return best_index


def _xlsx_sheet_names(zf: zipfile.ZipFile) -> dict[str, str]:
    """工作簿内部 sheet1.xml → 用户可见的「资产负债表-合并」等名称。"""

    try:
        workbook = zf.read("xl/workbook.xml").decode("utf-8", "ignore")
        rels = zf.read("xl/_rels/workbook.xml.rels").decode("utf-8", "ignore")
    except KeyError:
        return {}
    targets: dict[str, str] = {}
    for rel in re.findall(r"<Relationship\b[^>]*/?>", rels):
        rel_id = re.search(r'\bId="([^"]+)"', rel)
        target = re.search(r'\bTarget="([^"]+)"', rel)
        if not rel_id or not target:
            continue
        value = html_lib.unescape(target.group(1)).lstrip("/")
        if not value.startswith("xl/"):
            value = "xl/" + value
        targets[rel_id.group(1)] = re.sub(r"/+", "/", value)
    out: dict[str, str] = {}
    for sheet in re.findall(r"<sheet\b[^>]*/?>", workbook):
        name = re.search(r'\bname="([^"]+)"', sheet)
        rel_id = re.search(r'\br:id="([^"]+)"', sheet)
        if not name or not rel_id:
            continue
        target = targets.get(rel_id.group(1))
        if target:
            out[target] = html_lib.unescape(name.group(1))
    return out


def _xlsx_tables(data: bytes) -> list[TableBlock]:
    """从 .xlsx 里按工作表提取表格。"""

    out: list[TableBlock] = []
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        return out
    shared: list[str] = []
    if "xl/sharedStrings.xml" in zf.namelist():
        shared = documents._xml_runs(zf.read("xl/sharedStrings.xml").decode("utf-8", "ignore"), "si")  # noqa: SLF001
    styles = _xlsx_styles(zf)
    sheet_names = _xlsx_sheet_names(zf)
    sheet_files = [name for name in sheet_names if name in zf.namelist()]
    sheet_files.extend(
        name for name in sorted(zf.namelist())
        if re.match(r"xl/worksheets/sheet\d+\.xml$", name) and name not in sheet_files
    )
    for name in sheet_files:
        xml = zf.read(name).decode("utf-8", "ignore")
        parsed: list[tuple[int, dict[int, str]]] = []
        for row_xml in re.findall(r"<row\b.*?</row>", xml, re.S):
            row_attrs = re.match(r"<row\b([^>]*)>", row_xml)
            row_match = re.search(r'\br="(\d+)"', row_attrs.group(1) if row_attrs else "")
            row_number = int(row_match.group(1)) if row_match else len(parsed) + 1
            cells: dict[int, str] = {}
            for cell in re.findall(r"<c\b[^>]*/>|<c\b[^>]*>.*?</c>", row_xml, re.S):
                ref_match = re.match(r'<c\b[^>]*\br="([A-Z]+\d+)"', cell)
                if not ref_match:
                    continue
                col = _xlsx_column(ref_match.group(1))
                value = _xlsx_cell_value(cell, shared, styles)
                if col and value:
                    cells[col] = value
            if cells:
                parsed.append((row_number, cells))
        if parsed:
            header_index = _xlsx_header_index(parsed)
            period = _period_from_values(
                value for _row, cells in parsed[:header_index]
                for value in cells.values())
            parsed = parsed[header_index:]
            width = max((max(cells, default=0) for _row, cells in parsed), default=0)
            rows = [
                [cells.get(col, "") for col in range(1, width + 1)]
                for _row, cells in parsed
            ]
        else:
            period = ""
            rows = []
        if rows:
            sheet_name = sheet_names.get(name, Path(name).stem)
            report_type = _infer_report_type(
                " ".join([sheet_name] + [
                    cell for row in rows[:3] for cell in row
                ]))
            display_name = report_type or sheet_name
            if sheet_name and not re.fullmatch(r"sheet\d+", sheet_name):
                display_name = sheet_name
            out.append(TableBlock(
                name=display_name,
                rows=rows,
                sheet=sheet_name,
                report_type=report_type,
                period=period,
            ))
    return out


def _csv_table(path: Path) -> list[TableBlock]:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        try:
            text = path.read_text(encoding="gbk", errors="ignore")
        except OSError:
            return []
    delimiter = "\t" if path.suffix.lower() == ".tsv" else ","
    rows = [row for row in csv.reader(io.StringIO(text), delimiter=delimiter) if any(c.strip() for c in row)]
    report_type = _infer_report_type(
        " ".join(cell for row in rows[:3] for cell in row)) if rows else ""
    return [TableBlock(path.stem, rows, report_type=report_type)] if rows else []


def tables_of(path: Path, data: Optional[bytes] = None) -> list[TableBlock]:
    """从支持的文件里提取表格（xlsx / docx / csv / tsv）。"""

    ext = path.suffix.lower()
    if ext in (".csv", ".tsv"):
        return _csv_table(path)
    if data is None:
        try:
            data = path.read_bytes()
        except OSError:
            return []
    if ext in {".xlsx", ".xlsm", ".xltx"}:
        return _xlsx_tables(data)
    if ext in {".docx", ".docm", ".dotx"}:
        return _docx_tables(data)
    return []


def chunks_of(path: Path) -> tuple[list[Chunk], str]:
    """把一个文件切成块：正文按标题/长度切，表格转键值行。返回 (块列表, 备注)。"""

    chunks: list[Chunk] = []
    note = ""
    data: Optional[bytes] = None
    try:
        data = path.read_bytes()
    except OSError as exc:
        return [], f"读取失败：{exc}"

    ext = path.suffix.lower()
    doc = None
    doc_text = ""
    if ext not in {".csv", ".tsv", ".xlsx", ".xlsm", ".xltx"}:
        doc = documents.read_document(path, data)
        if doc.ok:
            doc_text = doc.text or ""
    doc_period = ""
    if doc_text:
        periods = query_periods(doc_text[:2000])
        doc_period = periods[0] if periods else ""

    # 1) 表格键值化
    for table in tables_of(path, data):
        if not table.period and doc_period:
            table = replace(table, period=doc_period)
        lines = _kv_lines(table.name, table.rows, sheet=table.sheet,
                          report_type=table.report_type, period=table.period)
        for line in lines:
            # 一条数据一行块：问答上下文按块截断时，目标记录不会被同块的其他行挤掉。
            while len(line) > CHUNK_SIZE:
                chunks.append(Chunk(section=table.name, kind="table",
                                    text=line[:CHUNK_SIZE]))
                line = line[CHUNK_SIZE - CHUNK_OVERLAP:]
            if line:
                chunks.append(Chunk(section=table.name, kind="table", text=line))

    # 2) 正文（纯表格文件不再重复索引原始文本，避免同一内容两份）
    if chunks and ext in (
            ".csv", ".tsv", ".xlsx", ".xlsm", ".xltx"):
        return chunks, ""
    if doc is None:
        doc = documents.read_document(path, data)
    note = doc.note or ""
    if not doc.ok:
        return chunks, note or "解析失败"
    text = doc.text or ""
    sections = re.split(r"(?m)^(\s*#{1,6}\s+.*)$", text)
    current = ""
    for piece in sections:
        if not piece or not piece.strip():
            continue
        if re.match(r"^\s*#{1,6}\s+", piece):
            current = piece.strip().lstrip("#").strip()
            continue
        body = piece.strip()
        while len(body) > CHUNK_SIZE:
            chunks.append(Chunk(section=current, kind="text", text=body[:CHUNK_SIZE]))
            body = body[CHUNK_SIZE - CHUNK_OVERLAP:]
        if body:
            chunks.append(Chunk(section=current, kind="text", text=body))
    return chunks, note


# --------------------------------------------------------------------------- #
# 索引
# --------------------------------------------------------------------------- #

SCHEMA = """
CREATE TABLE IF NOT EXISTS documents(
  id INTEGER PRIMARY KEY, path TEXT UNIQUE, title TEXT, kind TEXT,
  size INTEGER, mtime REAL, hash TEXT, owner TEXT,
  note TEXT, indexed_at TEXT, parser TEXT
);
CREATE TABLE IF NOT EXISTS chunks(
  id INTEGER PRIMARY KEY, doc_id INTEGER, seq INTEGER, section TEXT, kind TEXT, text TEXT,
  chunk_id TEXT
);
CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(seg, tokenize='unicode61');
CREATE INDEX IF NOT EXISTS idx_chunks_doc ON chunks(doc_id);
CREATE TABLE IF NOT EXISTS chunk_vectors(
  chunk_id TEXT PRIMARY KEY, doc_id INTEGER, model_key TEXT, dim INTEGER,
  vec BLOB NOT NULL, created_at TEXT, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_chunk_vectors_doc ON chunk_vectors(doc_id);
CREATE TABLE IF NOT EXISTS embedding_meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS table_sources(
  id INTEGER PRIMARY KEY,
  doc_id INTEGER NOT NULL,
  table_key TEXT NOT NULL,
  title TEXT NOT NULL,
  sheet_name TEXT NOT NULL,
  header_row INTEGER,
  record_count INTEGER NOT NULL,
  fingerprint TEXT NOT NULL,
  report_type TEXT NOT NULL DEFAULT '',
  period TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS table_columns(
  id INTEGER PRIMARY KEY,
  source_id INTEGER NOT NULL,
  ordinal INTEGER NOT NULL,
  name TEXT NOT NULL,
  normalized_name TEXT NOT NULL,
  data_type TEXT NOT NULL,
  number_format TEXT,
  aliases_json TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS table_records(
  id INTEGER PRIMARY KEY,
  source_id INTEGER NOT NULL,
  row_number INTEGER NOT NULL,
  record_hash TEXT NOT NULL,
  raw_json TEXT NOT NULL,
  display_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS table_values(
  record_id INTEGER NOT NULL,
  column_id INTEGER NOT NULL,
  text_norm TEXT NOT NULL DEFAULT '',
  number_value REAL,
  date_value TEXT,
  PRIMARY KEY(record_id, column_id)
);
CREATE INDEX IF NOT EXISTS idx_table_sources_doc ON table_sources(doc_id);
CREATE INDEX IF NOT EXISTS idx_table_columns_source ON table_columns(source_id, ordinal);
CREATE INDEX IF NOT EXISTS idx_table_records_source ON table_records(source_id, row_number);
CREATE INDEX IF NOT EXISTS idx_table_values_column_text ON table_values(column_id, text_norm);
CREATE INDEX IF NOT EXISTS idx_table_values_column_number ON table_values(column_id, number_value);
CREATE INDEX IF NOT EXISTS idx_table_values_column_date ON table_values(column_id, date_value);
"""


def _connect(kb_dir: Path) -> sqlite3.Connection:
    kb_dir.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(kb_dir / "index.db")
    con.executescript(SCHEMA)
    _migrate(con)
    return con


def delete_structured_doc(con: sqlite3.Connection, doc_id: int) -> None:
    """Delete all structured table rows belonging to one indexed document."""

    con.execute(
        "DELETE FROM table_values WHERE record_id IN ("
        "SELECT tr.id FROM table_records tr "
        "JOIN table_sources ts ON ts.id=tr.source_id WHERE ts.doc_id=?)",
        (doc_id,),
    )
    con.execute(
        "DELETE FROM table_records WHERE source_id IN "
        "(SELECT id FROM table_sources WHERE doc_id=?)", (doc_id,))
    con.execute(
        "DELETE FROM table_columns WHERE source_id IN "
        "(SELECT id FROM table_sources WHERE doc_id=?)", (doc_id,))
    con.execute("DELETE FROM table_sources WHERE doc_id=?", (doc_id,))


def store_structured_tables(con: sqlite3.Connection, doc_id: int,
                            path: Path, data: bytes) -> dict:
    """Replace structured Excel/CSV records for a document without committing."""

    delete_structured_doc(con, doc_id)
    tables = table_index.extract_tables(Path(path), data)
    record_count = 0
    for table in tables:
        source_id = con.execute(
            "INSERT INTO table_sources(doc_id,table_key,title,sheet_name,"
            "header_row,record_count,fingerprint,report_type,period,created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?)",
            (doc_id, table.table_key, table.title, table.sheet_name,
             table.header_row, len(table.records), table.fingerprint,
             table.report_type, table.period,
             time.strftime("%Y-%m-%d %H:%M:%S")),
        ).lastrowid
        column_ids: dict[str, int] = {}
        for column in table.columns:
            column_ids[column.name] = con.execute(
                "INSERT INTO table_columns(source_id,ordinal,name,normalized_name,"
                "data_type,number_format,aliases_json) VALUES(?,?,?,?,?,?,?)",
                (source_id, column.ordinal, column.name, column.normalized_name,
                 column.data_type, column.number_format,
                 json.dumps(column.aliases, ensure_ascii=False)),
            ).lastrowid
        for record in table.records:
            record_id = con.execute(
                "INSERT INTO table_records(source_id,row_number,record_hash,"
                "raw_json,display_json) VALUES(?,?,?,?,?)",
                (source_id, record.row_number, record.record_hash,
                 json.dumps(record.raw, ensure_ascii=False, default=str),
                 json.dumps(record.display, ensure_ascii=False)),
            ).lastrowid
            con.executemany(
                "INSERT INTO table_values(record_id,column_id,text_norm,"
                "number_value,date_value) VALUES(?,?,?,?,?)",
                [
                    (record_id, column_ids[name], value.text_norm,
                     value.number, value.date)
                    for name, value in record.values.items()
                    if name in column_ids
                ],
            )
            record_count += 1
    return {"tables": len(tables), "records": record_count}


_REPORT_ORDER = {"资产负债表": 0, "利润表": 1, "现金流量表": 2}


def _readonly_connect(kb_dir: Path) -> sqlite3.Connection:
    """Open an existing knowledge base strictly read-only.

    Preview endpoints must never migrate the schema, update a fingerprint or
    otherwise touch the index while somebody is simply looking at a report.
    """

    path = Path(kb_dir) / "index.db"
    if not path.is_file():
        raise FileNotFoundError(f"知识库索引不存在：{path}")
    con = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def _table_summary(item: dict, row: sqlite3.Row,
                   columns: list[dict]) -> dict:
    return {
        "id": int(row["id"]),
        "project": item["name"] or UNCATEGORIZED,
        "project_key": item.get("key") or "",
        "document_title": str(row["document_title"] or ""),
        "file_name": Path(str(row["document_path"] or "")).name,
        "kind": str(row["document_kind"] or ""),
        "table_title": str(row["title"] or ""),
        "sheet_name": str(row["sheet_name"] or ""),
        "header_row": row["header_row"],
        "report_type": str(row["report_type"] or ""),
        "period": str(row["period"] or ""),
        "row_count": int(row["record_count"] or 0),
        "column_count": len(columns),
        "columns": columns,
    }


def _table_display_columns(columns: list[dict]) -> list[dict]:
    """Give duplicate physical headers human-readable panel labels.

    A side-by-side balance sheet stores two ``项目`` columns as ``项目`` and
    ``项目_2``.  The suffix is an internal uniqueness aid, not a report label.
    """

    counts: dict[str, int] = {}
    for column in columns:
        base = re.sub(r"_\d+$", "", column["name"])
        counts[base] = counts.get(base, 0) + 1
    used: dict[str, int] = {}
    rendered: list[dict] = []
    for column in columns:
        base = re.sub(r"_\d+$", "", column["name"])
        used[base] = used.get(base, 0) + 1
        display = base
        if counts[base] > 1:
            display += f"（第{used[base]}栏）"
        rendered.append({**column, "display_name": display})
    return rendered


def structured_table_catalog(kb_root: Path = DEFAULT_KB_DIR,
                             scope: str = "") -> dict:
    """List persisted tables without parsing source files or rebuilding indexes."""

    root = Path(kb_root)
    targets = _scope_targets(root, scope)
    tables: list[dict] = []
    for item in targets:
        try:
            con = _readonly_connect(Path(item["dir"]))
        except (FileNotFoundError, sqlite3.DatabaseError):
            continue
        try:
            source_columns = {
                str(row[1]) for row in con.execute("PRAGMA table_info(table_sources)")
            }
            if not source_columns:
                continue
            report_type = (
                "COALESCE(ts.report_type,'')"
                if "report_type" in source_columns else "''"
            )
            period = (
                "COALESCE(ts.period,'')"
                if "period" in source_columns else "''"
            )
            rows = con.execute(
                "SELECT ts.id,ts.title,ts.sheet_name,ts.header_row,ts.record_count,"
                f"{report_type} AS report_type,{period} AS period,"
                "d.title AS document_title,d.path AS document_path,"
                "d.kind AS document_kind "
                "FROM table_sources ts JOIN documents d ON d.id=ts.doc_id "
                "ORDER BY ts.id"
            ).fetchall()
            column_rows = con.execute(
                "SELECT source_id,ordinal,name,normalized_name,data_type "
                "FROM table_columns ORDER BY source_id,ordinal"
            ).fetchall()
        except sqlite3.DatabaseError:
            continue
        finally:
            con.close()

        columns_by_source: dict[int, list[dict]] = {}
        for column in column_rows:
            columns_by_source.setdefault(int(column["source_id"]), []).append({
                "ordinal": int(column["ordinal"]),
                "name": str(column["name"]),
                "normalized_name": str(column["normalized_name"]),
                "data_type": str(column["data_type"]),
            })
        for row in rows:
            tables.append(_table_summary(
                item, row,
                _table_display_columns(columns_by_source.get(int(row["id"]), []))))

    tables.sort(key=lambda table: (
        table["period"] or "9999",
        _REPORT_ORDER.get(table["report_type"], 9),
        table["project"],
        table["document_title"],
        table["id"],
    ))
    result = {
        "tables": tables,
        "count": len(tables),
        "row_count": sum(table["row_count"] for table in tables),
        "periods": sorted({table["period"] for table in tables if table["period"]}),
        "report_types": sorted(
            {table["report_type"] for table in tables if table["report_type"]},
            key=lambda name: (_REPORT_ORDER.get(name, 9), name)),
        "scope": (scope or "").strip(),
    }
    if scope and not targets:
        result["warnings"] = [f"没有找到知识库分类「{scope}」"]
    return result


def structured_table_preview(kb_root: Path = DEFAULT_KB_DIR, *, project: str,
                             table_id: int, limit: int = 40,
                             offset: int = 0) -> dict:
    """Return headers and a bounded page of persisted rows for one table."""

    limit = max(1, min(int(limit), 200))
    offset = max(0, int(offset))
    targets = _scope_targets(Path(kb_root), project)
    if len(targets) != 1:
        raise ValueError(f"找不到知识库分类「{project}」")
    item = targets[0]
    con = _readonly_connect(Path(item["dir"]))
    try:
        source_columns = {
            str(row[1]) for row in con.execute("PRAGMA table_info(table_sources)")
        }
        if not source_columns:
            raise ValueError("这个知识库还没有结构化表")
        report_type = (
            "COALESCE(ts.report_type,'')"
            if "report_type" in source_columns else "''"
        )
        period = (
            "COALESCE(ts.period,'')"
            if "period" in source_columns else "''"
        )
        row = con.execute(
            "SELECT ts.id,ts.title,ts.sheet_name,ts.header_row,ts.record_count,"
            f"{report_type} AS report_type,{period} AS period,"
            "d.title AS document_title,d.path AS document_path,"
            "d.kind AS document_kind "
            "FROM table_sources ts JOIN documents d ON d.id=ts.doc_id "
            "WHERE ts.id=?", (int(table_id),),
        ).fetchone()
        if row is None:
            raise ValueError(f"找不到表 #{table_id}")
        columns = _table_display_columns([
            {
                "ordinal": int(column["ordinal"]),
                "name": str(column["name"]),
                "normalized_name": str(column["normalized_name"]),
                "data_type": str(column["data_type"]),
            }
            for column in con.execute(
                "SELECT ordinal,name,normalized_name,data_type FROM table_columns "
                "WHERE source_id=? ORDER BY ordinal", (int(table_id),),
            ).fetchall()
        ])
        total = int(con.execute(
            "SELECT COUNT(*) FROM table_records WHERE source_id=?",
            (int(table_id),),
        ).fetchone()[0])
        rows = con.execute(
            "SELECT row_number,display_json FROM table_records "
            "WHERE source_id=? ORDER BY row_number LIMIT ? OFFSET ?",
            (int(table_id), int(limit), int(offset)),
        ).fetchall()
    finally:
        con.close()

    rendered_rows: list[dict] = []
    for record in rows:
        try:
            values = json.loads(record["display_json"] or "{}")
        except (TypeError, ValueError):
            values = {}
        if not isinstance(values, dict):
            values = {}
        rendered_rows.append({
            "row_number": int(record["row_number"]),
            "values": {
                column["name"]: values.get(column["name"], "")
                for column in columns
            },
        })
    return {
        "table": _table_summary(item, row, columns),
        "columns": columns,
        "rows": rendered_rows,
        "row_count": total,
        "offset": int(offset),
        "limit": int(limit),
        "has_more": int(offset) + len(rendered_rows) < total,
    }


# --------------------------------------------------------------------------- #
# 分类知识库：一个分类 = 一个独立目录（独立 index.db + 独立 materials/）
# --------------------------------------------------------------------------- #

_BAD_DIR_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def safe_project_key(name: str) -> str:
    """分类名 → 目录名（去掉文件系统非法字符，保留中文便于直接翻目录）。"""

    key = _BAD_DIR_CHARS.sub("_", (name or "").strip()).strip().strip(".")
    key = re.sub(r"\s+", " ", key)[:64].strip()
    return key or UNCATEGORIZED


def project_dir(kb_root: Path = DEFAULT_KB_DIR, name: str = "") -> Path:
    """分类对应的知识库目录（不创建）。"""

    return Path(kb_root) / PROJECTS_DIRNAME / safe_project_key(name)


def ensure_project(kb_root: Path = DEFAULT_KB_DIR, name: str = "") -> Path:
    """创建（或复用）一个分类知识库目录，返回该分类的 kb_dir。"""

    root = Path(kb_root)
    key = safe_project_key(name)
    candidates = [root / PROJECTS_DIRNAME / key]
    # 目录名转义后可能撞车（A/B 与 A:B）→ 加短哈希区分，保证两个分类不混库
    if (root / PROJECTS_DIRNAME / key / "name.txt").exists():
        existing = (root / PROJECTS_DIRNAME / key / "name.txt").read_text(encoding="utf-8").strip()
        if existing and existing != (name or "").strip():
            suffix = hashlib.sha1((name or "").encode("utf-8")).hexdigest()[:6]
            candidates.append(root / PROJECTS_DIRNAME / f"{key}-{suffix}")
    dest = candidates[-1]
    (dest / MATERIALS_DIRNAME).mkdir(parents=True, exist_ok=True)
    label = (name or "").strip() or UNCATEGORIZED
    try:
        (dest / "name.txt").write_text(label, encoding="utf-8")
    except OSError:
        pass
    # 先建好空库：分类一创建就出现在下拉里，后续入库失败也不会"分类凭空消失"
    _connect(dest).close()
    return dest


def project_name(kb_dir: Path) -> str:
    """分类知识库的显示名（name.txt 缺失时退回目录名）。"""

    kb_dir = Path(kb_dir)
    try:
        label = (kb_dir / "name.txt").read_text(encoding="utf-8").strip()
    except OSError:
        label = ""
    return label or kb_dir.name


def list_projects(kb_root: Path = DEFAULT_KB_DIR) -> list[dict]:
    """列出全部分类知识库（含各自文档/块数），按名称排序。"""

    base = Path(kb_root) / PROJECTS_DIRNAME
    if not base.is_dir():
        return []
    out: list[dict] = []
    for child in sorted(base.iterdir(), key=lambda p: p.name):
        if not child.is_dir() or not (child / "index.db").exists():
            continue
        name = project_name(child)
        documents = chunks = tables = table_rows = 0
        try:
            con = sqlite3.connect(child / "index.db")
            try:
                documents = con.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
                chunks = con.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
                tables, table_rows = con.execute(
                    "SELECT COUNT(*), COALESCE(SUM(record_count),0) "
                    "FROM table_sources").fetchone()
            finally:
                con.close()
        except sqlite3.DatabaseError:
            pass
        out.append({"name": name, "key": child.name, "dir": str(child),
                    "documents": documents, "chunks": chunks,
                    "tables": int(tables or 0),
                    "table_rows": int(table_rows or 0)})
    return sorted(out, key=lambda item: item["name"])


def _chunk_id(kind: str, section: str, text: str) -> str:
    """稳定的内容寻址 chunk id：内容不变 → id 不变 → 向量可复用。"""

    raw = f"{kind or ''}\x1f{section or ''}\x1f{text or ''}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _migrate(con: sqlite3.Connection) -> None:
    """老库升级：补齐检索与结构化表格所需列并回填（幂等）。"""

    cols = {row[1] for row in con.execute("PRAGMA table_info(chunks)")}
    if "chunk_id" not in cols:
        con.execute("ALTER TABLE chunks ADD COLUMN chunk_id TEXT")
    con.execute("CREATE INDEX IF NOT EXISTS idx_chunks_chunk_id ON chunks(chunk_id)")
    doc_cols = {row[1] for row in con.execute("PRAGMA table_info(documents)")}
    if "parser" not in doc_cols:
        # 没有解析器指纹的老库：下次索引时会被判定为"需要重新解析"，
        # 这正是我们想要的（解析器升级后老的乱码文本要重算）。
        con.execute("ALTER TABLE documents ADD COLUMN parser TEXT")
    table_cols = {row[1] for row in con.execute("PRAGMA table_info(table_sources)")}
    if "report_type" not in table_cols:
        con.execute(
            "ALTER TABLE table_sources ADD COLUMN report_type TEXT NOT NULL DEFAULT ''")
    if "period" not in table_cols:
        con.execute(
            "ALTER TABLE table_sources ADD COLUMN period TEXT NOT NULL DEFAULT ''")
    con.execute(
        "CREATE INDEX IF NOT EXISTS idx_table_sources_report "
        "ON table_sources(report_type, period)")
    pending = con.execute(
        "SELECT id, kind, section, text FROM chunks WHERE chunk_id IS NULL OR chunk_id=''"
    ).fetchall()
    if pending:
        con.executemany(
            "UPDATE chunks SET chunk_id=? WHERE id=?",
            [(_chunk_id(kind, section, text), cid) for cid, kind, section, text in pending],
        )
    con.commit()


def _hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def parser_signature() -> str:
    """解析器指纹：能用的解析库变了 / 解析逻辑改了 → 已入库文件需要重新解析。

    为什么要它：文件哈希只看字节，装了 pypdf 之后"文件没变"但抽取能力变了，
    只用哈希判断会永远跳过，老的乱码文本就留在库里了。

    也把远程 OCR 的引擎版本算进来：接上 OCR 之后，之前判为"扫描件/乱码"而没入库的文件
    必须重新解析一次，否则它们会永远停在 ``ok=False`` 的状态。
    """

    import importlib.util

    from . import ocr

    libraries = [name for name in ("pypdf", "PyPDF2", "pdfminer")   # 与 documents._extract_pdf 顺序一致
                 if importlib.util.find_spec(name) is not None]
    return (PARSER_VERSION + "+" + ("+".join(libraries) if libraries else "naive")
            + "+" + ocr.signature())


_JUNK_NAMES = {".DS_Store", "Thumbs.db", "desktop.ini", "index.db", "name.txt"}
_JUNK_DIRS = {"__MACOSX", "__pycache__", "node_modules", ".git", ".svn"}


def _junk_file(path: Path) -> bool:
    if path.name in _JUNK_NAMES or path.name.startswith(("~$", ".")):
        return True
    return any(part in _JUNK_DIRS for part in path.parts)


def iter_files(paths: Iterable[str | Path]) -> list[Path]:
    """展开文件/目录。

    文件夹入库不再按扩展名白名单丢弃文件：所有普通文件都会进入解析器，
    解析不了的会在文档备注里说明原因。只跳过系统隐藏文件、Office 临时锁文件
    和代码缓存目录。
    """

    out: list[Path] = []
    for item in paths:
        p = Path(item).expanduser()
        if p.is_dir():
            out.extend(sorted(
                q for q in p.rglob("*")
                if q.is_file() and not _junk_file(q)
            ))
        elif p.is_file() and not _junk_file(p):
            out.append(p)
    return out


def _safe_archive_target(dest: Path, member: str) -> Path | None:
    """Turn an archive member name into a path below ``dest`` (or None)."""

    raw = str(member or "").replace("\\", "/").strip()
    if raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
        return None
    parts = []
    for part in raw.split("/"):
        if not part:
            continue
        if part == ".":
            continue
        if part == "..":
            return None
        if part in _JUNK_DIRS or part in _JUNK_NAMES or part.startswith("."):
            continue
        parts.append(part)
    if not parts:
        return None
    target = (dest.joinpath(*parts)).resolve()
    try:
        target.relative_to(dest.resolve())
    except ValueError:
        return None
    return target


def _extract_zip_archive(data: bytes, dest: Path, limit_files: int, limit_bytes: int) -> tuple[int, list[str]]:
    count, total, notes = 0, 0, []
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, ValueError) as exc:
        return 0, [f"zip 容器损坏：{type(exc).__name__}"]
    for info in zf.infolist():
        if info.is_dir():
            continue
        if info.flag_bits & 0x1:
            notes.append(f"{info.filename} 已加密，跳过")
            continue
        target = _safe_archive_target(dest, info.filename)
        if target is None:
            continue
        if count >= limit_files or total + info.file_size > limit_bytes:
            notes.append("压缩包展开超过数量/大小上限，剩余文件跳过")
            break
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            with zf.open(info) as src, target.open("wb") as fh:
                while True:
                    block = src.read(1 << 20)
                    if not block:
                        break
                    total += len(block)
                    if total > limit_bytes:
                        raise ValueError("解压后超过大小上限")
                    fh.write(block)
        except (OSError, ValueError, zipfile.BadZipFile) as exc:
            notes.append(f"{info.filename} 展开失败：{type(exc).__name__}")
            continue
        count += 1
    return count, notes


def _extract_tar_archive(data: bytes, dest: Path, limit_files: int, limit_bytes: int) -> tuple[int, list[str]]:
    count, total, notes = 0, 0, []
    try:
        tf = tarfile.open(fileobj=io.BytesIO(data), mode="r:*")
    except (tarfile.TarError, OSError) as exc:
        return 0, [f"tar 容器损坏：{type(exc).__name__}"]
    with tf:
        for member in tf:
            if not member.isfile():
                continue
            target = _safe_archive_target(dest, member.name)
            if target is None:
                continue
            if count >= limit_files or total + member.size > limit_bytes:
                notes.append("压缩包展开超过数量/大小上限，剩余文件跳过")
                break
            src = tf.extractfile(member)
            if src is None:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                with src, target.open("wb") as fh:
                    while True:
                        block = src.read(1 << 20)
                        if not block:
                            break
                        total += len(block)
                        if total > limit_bytes:
                            raise ValueError("解压后超过大小上限")
                        fh.write(block)
            except (OSError, ValueError) as exc:
                notes.append(f"{member.name} 展开失败：{type(exc).__name__}")
                continue
            count += 1
    return count, notes


def _extract_external_archive(path: Path, dest: Path, limit_files: int,
                              limit_bytes: int) -> tuple[int, list[str]]:
    """7z/RAR：用系统 libarchive（bsdtar / Windows tar）按成员安全展开。"""

    tool = shutil.which("bsdtar") or shutil.which("tar")
    if not tool:
        return 0, [f"当前环境不支持自动展开 {path.suffix} 压缩包"]
    try:
        listed = subprocess.run([tool, "-tf", str(path)], capture_output=True,
                                timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 0, [f"压缩包读取失败：{type(exc).__name__}"]
    if listed.returncode != 0:
        detail = (listed.stderr or b"").decode("utf-8", "ignore")[-160:]
        return 0, [f"压缩包读取失败{('：' + detail) if detail else ''}"]
    count, total, notes = 0, 0, []
    for raw in listed.stdout.decode("utf-8", "ignore").splitlines():
        member = raw.strip()
        if not member or member.endswith("/"):
            continue
        target = _safe_archive_target(dest, member)
        if target is None:
            continue
        if count >= limit_files:
            notes.append("压缩包展开超过数量上限，剩余文件跳过")
            break
        try:
            proc = subprocess.run([tool, "-xOf", str(path), member],
                                  capture_output=True, timeout=120)
        except (OSError, subprocess.TimeoutExpired) as exc:
            notes.append(f"{member} 展开失败：{type(exc).__name__}")
            continue
        if proc.returncode != 0:
            notes.append(f"{member} 展开失败")
            continue
        blob = proc.stdout
        total += len(blob)
        if total > limit_bytes:
            notes.append("压缩包展开超过大小上限，剩余文件跳过")
            break
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(blob)
        count += 1
    return count, notes


def _expand_archives(files: list[Path], kb_dir: Path, log=None,
                     *, depth: int = 0, limit_files: int = 5000,
                     limit_bytes: int = 2 * 1024 ** 3) -> tuple[list[Path], dict]:
    """把压缩包安全展开到 ``<kb_dir>/extracted/``，递归处理嵌套压缩包。"""

    emit = log or (lambda _m: None)
    stats = {"archives": 0, "extracted": 0, "errors": []}
    if depth > 4:
        return files, stats
    root = Path(kb_dir) / EXTRACTED_DIRNAME
    if depth == 0 and root.is_dir():
        # 原压缩包已删除/改名 → 清掉它的展开目录；下次 prune 会同步删索引。
        for child in list(root.iterdir()):
            marker = child / ".source"
            if not marker.is_file():
                continue
            try:
                source = Path(marker.read_text(encoding="utf-8").strip())
            except OSError:
                continue
            if source and not source.exists():
                shutil.rmtree(child, ignore_errors=True)
    out: list[Path] = []
    for path in files:
        suffix = path.suffix.lower()
        is_archive = suffix in ARCHIVE_EXTS or path.name.lower().endswith(".tar.gz")
        if not is_archive:
            out.append(path)
            continue
        try:
            data = path.read_bytes()
        except OSError as exc:
            stats["errors"].append(f"{path.name}: {exc}")
            continue
        digest = hashlib.sha1(data).hexdigest()[:10]
        stem = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff._-]+", "_", path.name)[:80]
        dest = root / f"{stem}-{digest}"
        marker = dest / ".complete"
        if marker.is_file():
            extracted = [q for q in dest.rglob("*") if q.is_file() and not _junk_file(q)]
        else:
            # 同一路径的压缩包内容变了 → 删掉旧版本展开结果，避免旧内容继续被检索。
            if root.is_dir():
                for sibling in list(root.iterdir()):
                    if sibling == dest:
                        continue
                    src_mark = sibling / ".source"
                    try:
                        same_source = (src_mark.is_file()
                                       and src_mark.read_text(encoding="utf-8").strip()
                                       == str(path.resolve()))
                    except OSError:
                        same_source = False
                    if same_source:
                        shutil.rmtree(sibling, ignore_errors=True)
            dest.mkdir(parents=True, exist_ok=True)
            if path.name.lower().endswith((
                    ".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2",
                    ".tar.xz", ".txz")):
                count, notes = _extract_tar_archive(data, dest, limit_files, limit_bytes)
            elif suffix == ".zip":
                count, notes = _extract_zip_archive(data, dest, limit_files, limit_bytes)
            elif suffix == ".gz":
                try:
                    with gzip.GzipFile(fileobj=io.BytesIO(data)) as gz:
                        blob = gz.read(limit_bytes + 1)
                except (OSError, EOFError) as exc:
                    count, notes = 0, [f"gzip 解压失败：{type(exc).__name__}"]
                else:
                    if len(blob) > limit_bytes:
                        count, notes = 0, ["gzip 解压后超过大小上限"]
                    else:
                        name = path.name[:-3] or "file"
                        target = _safe_archive_target(dest, name) or (dest / "file")
                        target.write_bytes(blob)
                        count, notes = 1, []
            elif suffix in (".bz2", ".xz"):
                try:
                    if suffix == ".bz2":
                        blob = bz2.BZ2Decompressor().decompress(
                            data, max_length=limit_bytes + 1)
                    else:
                        blob = lzma.LZMADecompressor().decompress(
                            data, max_length=limit_bytes + 1)
                except (OSError, EOFError, lzma.LZMAError) as exc:
                    count, notes = 0, [f"{suffix} 解压失败：{type(exc).__name__}"]
                else:
                    if len(blob) > limit_bytes:
                        count, notes = 0, [f"{suffix} 解压后超过大小上限"]
                    else:
                        name = path.name[:-len(suffix)] or "file"
                        target = _safe_archive_target(dest, name) or (dest / "file")
                        target.write_bytes(blob)
                        count, notes = 1, []
            else:
                count, notes = _extract_external_archive(
                    path, dest, limit_files, limit_bytes)
            stats["archives"] += 1
            stats["extracted"] += count
            for note in notes:
                stats["errors"].append(f"{path.name}: {note}")
                emit(f"        ⚠ 压缩包 {path.name}：{note}")
            if count:
                emit(f"        压缩包 {path.name} 展开 {count} 个文件")
            if count:
                try:
                    marker.write_text("ok", encoding="utf-8")
                    (dest / ".source").write_text(str(path.resolve()), encoding="utf-8")
                except OSError:
                    pass
            extracted = [q for q in dest.rglob("*") if q.is_file() and not _junk_file(q)]
        nested, nested_stats = _expand_archives(
            extracted, kb_dir, log=emit, depth=depth + 1,
            limit_files=limit_files, limit_bytes=limit_bytes,
        )
        out.extend(nested)
        stats["archives"] += nested_stats["archives"]
        stats["extracted"] += nested_stats["extracted"]
        stats["errors"].extend(nested_stats["errors"])
    # 去重并保持稳定顺序
    unique: list[Path] = []
    seen: set[str] = set()
    for path in out:
        key = str(path.resolve())
        if key not in seen:
            seen.add(key)
            unique.append(path)
    return unique, stats


# --------------------------------------------------------------------------- #
# 向量索引（本地 Embedding，与 chunks 用 chunk_id 关联）
# --------------------------------------------------------------------------- #

def _set_meta(con: sqlite3.Connection, values: dict) -> None:
    con.executemany(
        "INSERT OR REPLACE INTO embedding_meta(key,value) VALUES(?,?)",
        [(str(k), str(v)) for k, v in values.items()],
    )
    con.commit()


def _meta(con: sqlite3.Connection) -> dict:
    try:
        return dict(con.execute("SELECT key, value FROM embedding_meta").fetchall())
    except sqlite3.DatabaseError:
        return {}


def _vector_counts(con: sqlite3.Connection, model_key: str) -> tuple[int, int, int]:
    """返回 (chunk 总数, 属于当前模型的向量可覆盖的 chunk 数, 向量行总数)。"""

    total = int(con.execute("SELECT COUNT(*) FROM chunks").fetchone()[0])
    current = int(con.execute(
        "SELECT COUNT(*) FROM chunks c JOIN chunk_vectors v"
        " ON v.chunk_id = c.chunk_id AND v.model_key = ?", (model_key,)).fetchone()[0])
    stored = int(con.execute("SELECT COUNT(*) FROM chunk_vectors").fetchone()[0])
    return total, current, stored


def _pending_vectors(con: sqlite3.Connection, model_key: str) -> list[tuple]:
    """还缺向量的 chunk：(chunk_id, doc_id, section, text)，按 id 稳定排序。"""

    return con.execute(
        "SELECT c.chunk_id, c.doc_id, c.section, c.text FROM chunks c"
        " LEFT JOIN chunk_vectors v ON v.chunk_id = c.chunk_id AND v.model_key = ?"
        " WHERE v.chunk_id IS NULL AND c.chunk_id IS NOT NULL"
        " GROUP BY c.chunk_id ORDER BY MIN(c.id)",
        (model_key,),
    ).fetchall()


def sync_vectors(con: sqlite3.Connection, *, log=None, force: bool = False,
                 cfg=None, kb_dir: Optional[Path] = None) -> dict:
    """把缺失的 chunk 向量补齐（幂等）。失败时保留已算出的部分，并记录错误。

    关键性质：
    * 未变的 chunk（``chunk_id`` 相同）直接复用已有向量，不重复计算；
    * 换模型/换配置后旧向量不再被认作可用向量（``model_key`` 不同）；
    * 中途失败 → 已提交的向量保留，``last_run_ok=0`` + 错误信息落库，
      下次索引会只补缺失部分（可安全重试）；
    * 不完整/损坏时绝不假装成功：调用方据 ``ok`` / ``coverage`` 决定降级。
    """

    emit = log or (lambda _m: None)
    cfg = cfg or embedding.config()
    stats = {
        "enabled": cfg.enabled, "ok": True, "error": "", "model": cfg.model,
        "model_key": cfg.model_key, "embedded": 0, "reused": 0,
        "stale_removed": 0, "orphan_removed": 0, "corrupt_removed": 0,
        "chunks": 0, "vectors": 0, "pending_before": 0,
        "coverage": 1.0, "dim": 0,
    }
    if not cfg.enabled:
        stats["ok"] = False
        stats["error"] = "向量检索已关闭（KB_VECTOR_ENABLED=0）：本次只更新 BM25 索引"
        emit("        向量检索已关闭（KB_VECTOR_ENABLED=0），只更新关键词索引")
        return stats

    meta_dim = 0
    try:
        meta_dim = int(_meta(con).get("dim") or 0)
    except (TypeError, ValueError):
        meta_dim = 0

    # 1) 清掉不属于当前模型/配置的向量、维度/字节数不一致的坏向量，以及孤儿向量
    if force:
        removed = con.execute("DELETE FROM chunk_vectors").rowcount or 0
        reason = "强制重建"
    else:
        removed = con.execute(
            "DELETE FROM chunk_vectors WHERE model_key <> ?", (cfg.model_key,)).rowcount or 0
        reason = "模型/配置变化"
    corrupt = con.execute(
        "DELETE FROM chunk_vectors WHERE dim <= 0 OR length(vec) <> dim * 4").rowcount or 0
    if meta_dim:
        corrupt += con.execute(
            "DELETE FROM chunk_vectors WHERE dim <> ?", (meta_dim,)).rowcount or 0
    orphan = con.execute(
        "DELETE FROM chunk_vectors WHERE chunk_id NOT IN"
        " (SELECT chunk_id FROM chunks WHERE chunk_id IS NOT NULL)").rowcount or 0
    con.commit()
    if removed:
        stats["stale_removed"] = removed
        emit(f"        清除 {removed} 条过期向量（{reason}）")
    if orphan:
        stats["orphan_removed"] = orphan
        emit(f"        清除 {orphan} 条孤儿向量（对应 chunk 已删除）")
    if corrupt:
        stats["corrupt_removed"] = corrupt
        emit(f"        清除 {corrupt} 条损坏向量（维度/长度与索引元数据不一致）")
    if not cfg.auto_rebuild and not force:
        leftover = int(con.execute(
            "SELECT COUNT(*) FROM chunk_vectors WHERE model_key <> ?",
            (cfg.model_key,)).fetchone()[0])
        if leftover:
            emit(f"        提示：库内还有 {leftover} 条其它模型的向量（KB_VECTOR_AUTO_REBUILD=0，未清除）")

    pending = _pending_vectors(con, cfg.model_key)
    stats["pending_before"] = len(pending)
    if not pending:
        _record_vector_meta(con, cfg, ok=True, error="", embedded=0)
        total, current, _stored = _vector_counts(con, cfg.model_key)
        stats.update(chunks=total, vectors=current,
                     coverage=(current / total if total else 1.0),
                     reused=current)
        emit(f"        向量索引已是最新（{current}/{total} 块）")
        return stats

    # 2) 加载本地编码器（失败则给出可读错误，BM25 仍可用）
    try:
        encoder = embedding.encoder(cfg)
    except embedding.EmbeddingUnavailable as exc:
        stats["ok"] = False
        stats["error"] = str(exc)
        _record_vector_meta(con, cfg, ok=False, error=str(exc), embedded=0)
        emit(f"        向量不可用：{exc}")
        total, current, _stored = _vector_counts(con, cfg.model_key)
        stats.update(chunks=total, vectors=current,
                     coverage=(current / total if total else 1.0))
        return stats
    stats["dim"] = encoder.dimension
    if meta_dim and meta_dim != encoder.dimension:
        extra_removed = con.execute(
            "DELETE FROM chunk_vectors WHERE dim <> ?", (encoder.dimension,)).rowcount or 0
        if extra_removed:
            stats["corrupt_removed"] = int(stats.get("corrupt_removed", 0)) + extra_removed
            con.commit()
    reused = int(con.execute(
        "SELECT COUNT(*) FROM chunks c JOIN chunk_vectors v"
        " ON v.chunk_id = c.chunk_id AND v.model_key = ?", (cfg.model_key,)).fetchone()[0])

    # 3) 批量编码（同一内容只编码一次），逐批提交 → 中断也不会丢已算出的部分
    unique: dict[str, str] = {}
    doc_of: dict[str, int] = {}
    for chunk_id, doc_id, section, text in pending:
        doc_of[chunk_id] = int(doc_id)
        if chunk_id not in unique:
            unique[chunk_id] = f"{section}\n{text}" if section else (text or "")
    keys = list(unique)
    step = max(1, cfg.batch_size * 16)
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    for start in range(0, len(keys), step):
        block = keys[start:start + step]
        try:
            matrix = encoder.encode([unique[k] for k in block], batch_size=cfg.batch_size,
                                    prefix=cfg.doc_prefix, max_chars=cfg.max_chars)
            rows = [
                (key, doc_of.get(key, 0), cfg.model_key, encoder.dimension,
                 embedding.to_blob(matrix[index]), now, now)
                for index, key in enumerate(block)
            ]
            con.executemany(
                "INSERT OR REPLACE INTO chunk_vectors"
                "(chunk_id,doc_id,model_key,dim,vec,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?)", rows)
            con.commit()
        except Exception as exc:  # noqa: BLE001 - 单批失败不该丢掉已有结果
            stats["ok"] = False
            stats["error"] = f"向量生成失败：{type(exc).__name__}: {exc}"
            break
        stats["embedded"] = int(stats["embedded"]) + len(block)
        emit(f"        向量 {min(start + len(block), len(keys))}/{len(keys)} 块")

    total, current, _stored = _vector_counts(con, cfg.model_key)
    stats.update(chunks=total, vectors=current,
                 coverage=(current / total if total else 1.0), reused=reused)
    _record_vector_meta(con, cfg, ok=bool(stats["ok"]), error=str(stats["error"]),
                        embedded=int(stats["embedded"]), dim=encoder.dimension)
    if stats["ok"]:
        emit(f"        向量索引完成：{current}/{total} 块（新算 {stats['embedded']}，复用 {reused}）")
    else:
        emit(f"        向量索引不完整（{current}/{total} 块）：{stats['error']}")
    return stats


def _record_vector_meta(con: sqlite3.Connection, cfg, *, ok: bool, error: str,
                        embedded: int, dim: int = 0) -> None:
    total, current, _stored = _vector_counts(con, cfg.model_key)
    _set_meta(con, {
        "model": cfg.model,
        "model_key": cfg.model_key,
        "dim": dim or _meta(con).get("dim", ""),
        "index_version": cfg.index_version,
        "doc_prefix": cfg.doc_prefix,
        "max_chars": cfg.max_chars,
        "query_prefix": cfg.query_prefix,
        "device": cfg.device,
        "chunks": total,
        "vectors": current,
        "coverage": round(current / total, 4) if total else 1.0,
        "embedded_this_run": embedded,
        "last_run_ok": "1" if ok else "0",
        "last_error": error[:500],
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    })


def vector_status(kb_dir: Path = DEFAULT_KB_DIR, probe: bool = False) -> dict:
    """向量索引状态：够不够用、是否需要重建、上次失败原因。

    ``probe=True`` 会真正加载一次模型（慢，约数秒到数十秒），用于确认「能推理」；
    默认只做廉价检查（开关、目录、依赖是否装得上）。
    """

    cfg = embedding.config()
    con = _connect(Path(kb_dir))
    try:
        meta = _meta(con)
        total, current, stored = _vector_counts(con, cfg.model_key)
        available, reason = embedding.available(cfg, probe=probe)
        pending = max(0, total - current)
        stale = max(0, stored - current)
        dim = int(meta.get("dim") or 0) or None
        corrupt = int(con.execute(
            "SELECT COUNT(*) FROM chunk_vectors WHERE dim <= 0 OR length(vec) <> dim * 4"
            + (f" OR dim <> {int(dim)}" if dim else "")).fetchone()[0])
        matched = (meta.get("model") == cfg.model and meta.get("model_key") == cfg.model_key)
        # 空库（还没有任何 chunk）不算"未就绪"：没有东西需要向量，等入库时自然会生成。
        mismatch = total > 0 and not matched
        ready = bool(cfg.enabled and available and not mismatch
                     and pending == 0 and stale == 0 and corrupt == 0)
        if not cfg.enabled:
            reason = "向量检索已关闭（KB_VECTOR_ENABLED=0）"
        elif total == 0:
            reason = reason or "知识库还是空的：上传文件入库时会自动生成向量"
        elif mismatch:
            reason = reason or "向量索引与当前模型/配置不一致，需重建（kb.reindex_vectors）"
        elif corrupt:
            reason = reason or f"检测到 {corrupt} 条损坏向量，需重建（kb.reindex_vectors）"
        elif pending:
            reason = reason or f"还有 {pending} 个 chunk 没有向量，需重建/续算"
        return {
            "enabled": cfg.enabled,
            "ready": ready,
            "available": available,
            "reason": reason,
            "model": cfg.model,
            "model_key": cfg.model_key,
            "stored_model": meta.get("model", ""),
            "stored_model_key": meta.get("model_key", ""),
            "dim": dim,
            "local_path": cfg.local_path,
            "index_version": cfg.index_version,
            "stored_index_version": meta.get("index_version", ""),
            "index_db": str(Path(kb_dir) / "index.db"),
            "chunks": total,
            "vectors": current,
            "stored_vectors": stored,
            "pending": pending,
            "stale_vectors": stale,
            "corrupt_vectors": corrupt,
            "coverage": round(current / total, 4) if total else 1.0,
            "last_run_ok": meta.get("last_run_ok", ""),
            "last_error": meta.get("last_error", ""),
            "updated_at": meta.get("updated_at", ""),
        }
    finally:
        con.close()


def reindex_vectors(kb_dir: Path = DEFAULT_KB_DIR, *, force: bool = False,
                    log=None) -> dict:
    """安全重建向量索引（不动 BM25 索引、不动原文件）。

    ``force=False``：只补缺失/过期部分（增量续算）。
    ``force=True`` ：丢弃并重算全部向量（模型切换、怀疑索引损坏时用）。
    """

    cfg = embedding.config()
    con = _connect(Path(kb_dir))
    try:
        stats = sync_vectors(con, log=log, force=force, cfg=cfg, kb_dir=Path(kb_dir))
    finally:
        con.close()
    return {"stats": stats, "status": vector_status(kb_dir)}


def reindex_all(kb_root: Path = DEFAULT_KB_DIR, *, force: bool = False,
                log=None) -> dict:
    """对所有分类知识库重建向量；没有分类目录时按单库处理。"""

    projects = list_projects(kb_root)
    if not projects:
        return reindex_vectors(Path(kb_root), force=force, log=log)
    per_project: list[dict] = []
    ok = True
    embedded = reused = chunks = vectors = 0
    for item in projects:
        outcome = reindex_vectors(Path(item["dir"]), force=force, log=log)
        stats = outcome.get("stats") or {}
        ok = ok and bool(stats.get("ok"))
        embedded += int(stats.get("embedded") or 0)
        reused += int(stats.get("reused") or 0)
        chunks += int(stats.get("chunks") or 0)
        vectors += int(stats.get("vectors") or 0)
        per_project.append({"project": item["name"], "stats": stats,
                            "status": outcome.get("status") or {}})
    return {
        "stats": {"ok": ok, "embedded": embedded, "reused": reused,
                  "chunks": chunks, "vectors": vectors,
                  "coverage": round(vectors / chunks, 4) if chunks else 1.0},
        "projects": per_project,
        "status": overview(kb_root)["vector"],
    }


def index(paths: Iterable[str | Path], kb_dir: Path = DEFAULT_KB_DIR,
          owner: str = "", prune: bool = True, log=None, vectors: bool = True,
          rebuild_vectors: bool = False) -> dict:
    """索引/更新文档（按哈希增量）并补齐本地向量。返回统计信息。

    ``vectors=False`` 只更新 BM25 索引（向量索引保持原样，用于临时跳过向量化）；
    ``rebuild_vectors=True`` 丢弃并重算全部向量（换模型/怀疑损坏时用）。
    """

    emit = log or (lambda _m: None)
    files = iter_files(paths)
    files, archive_stats = _expand_archives(files, Path(kb_dir), log=emit)
    con = _connect(Path(kb_dir))
    parser = parser_signature()
    stats = {"files": len(files), "added": 0, "updated": 0, "skipped": 0, "removed": 0,
             "chunks": 0, "reparsed": 0, "low_quality": 0,
             "structured_tables": 0, "structured_records": 0,
             "archives": archive_stats["archives"],
             "extracted": archive_stats["extracted"]}
    try:
        known = {row[0]: (row[1], row[2], row[3]) for row in con.execute(
            "SELECT path, id, hash, parser FROM documents")}
        seen: set[str] = set()
        for path in files:
            key = str(path.resolve())
            seen.add(key)
            try:
                digest = _hash(path)
            except OSError as exc:
                emit(f"        跳过 {path.name}：{exc}")
                continue
            prev = known.get(key)
            if prev and prev[1] == digest and prev[2] == parser:
                stats["skipped"] += 1
                continue
            if prev and prev[1] == digest:
                stats["reparsed"] += 1
                emit(f"        重新解析 {path.name}（解析器/依赖有变化，原文未变）")

            chunks, note = chunks_of(path)
            if prev:
                con.execute("DELETE FROM fts WHERE rowid IN (SELECT id FROM chunks WHERE doc_id=?)", (prev[0],))
                con.execute("DELETE FROM chunks WHERE doc_id=?", (prev[0],))
                con.execute(
                    "UPDATE documents SET hash=?,size=?,mtime=?,note=?,indexed_at=?,parser=? WHERE id=?",
                    (digest, path.stat().st_size, path.stat().st_mtime, note,
                     time.strftime("%Y-%m-%d %H:%M:%S"), parser, prev[0]),
                )
                doc_id = prev[0]
                stats["updated"] += 1
            else:
                cur = con.execute(
                    "INSERT INTO documents(path,title,kind,size,mtime,hash,owner,"
                    "note,indexed_at,parser) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (key, path.stem, path.suffix.lower().lstrip("."), path.stat().st_size,
                     path.stat().st_mtime, digest, owner, note,
                     time.strftime("%Y-%m-%d %H:%M:%S"), parser),
                )
                doc_id = int(cur.lastrowid)
                stats["added"] += 1

            try:
                structured = store_structured_tables(
                    con, doc_id, path, path.read_bytes())
            except (OSError, zipfile.BadZipFile, UnicodeError) as exc:
                emit(f"        ⚠ {path.name} 结构化表格写入失败：{type(exc).__name__}")
            else:
                stats["structured_tables"] += structured["tables"]
                stats["structured_records"] += structured["records"]

            for seq, chunk in enumerate(chunks):
                chunk_id = _chunk_id(chunk.kind, chunk.section, chunk.text)
                cur = con.execute(
                    "INSERT INTO chunks(doc_id,seq,section,kind,text,chunk_id) VALUES(?,?,?,?,?,?)",
                    (doc_id, seq, chunk.section, chunk.kind, chunk.text, chunk_id),
                )
                con.execute("INSERT INTO fts(rowid, seg) VALUES(?,?)",
                            (int(cur.lastrowid), _seg_for_index(f"{chunk.section} {chunk.text}")))
                stats["chunks"] += 1
            if not chunks and note:
                stats["low_quality"] += 1
                emit(f"        ⚠ {path.name} 未写入文本：{note}")
            emit(f"        {'更新' if prev else '新增'} {path.name}（{len(chunks)} 块）")

        if prune:
            for key, (doc_id, _old_hash, _parser) in known.items():
                if key not in seen and not Path(key).exists():
                    delete_structured_doc(con, doc_id)
                    con.execute("DELETE FROM fts WHERE rowid IN (SELECT id FROM chunks WHERE doc_id=?)", (doc_id,))
                    con.execute("DELETE FROM chunks WHERE doc_id=?", (doc_id,))
                    con.execute("DELETE FROM chunk_vectors WHERE doc_id=?", (doc_id,))
                    con.execute("DELETE FROM documents WHERE id=?", (doc_id,))
                    stats["removed"] += 1
        con.commit()

        if vectors:
            vector_stats = sync_vectors(con, log=emit, force=rebuild_vectors,
                                        cfg=retrieval_config()["embedding"],
                                        kb_dir=Path(kb_dir))
            stats["vectors"] = vector_stats
        else:
            stats["vectors"] = {"enabled": False, "ok": True,
                                "error": "本次调用 vectors=False：未更新向量索引"}
    finally:
        con.close()
    return stats


def _match_tokens(tokens: list[str], mode: str) -> str:
    if not tokens:
        return ""
    joiner = " OR " if mode == "or" else " "
    return joiner.join(f'"{t}"' for t in tokens)


def _match_query(seg: str, mode: str) -> str:
    return _match_tokens([t for t in seg.split() if t], mode)


_LOOKUP_QUERY = re.compile(
    r"(项目名称|项目编号|序号|编号|ID)\s*"
    r"(?:为|是|等于|[:：=])?\s*"
    r"(?:[\"'“”](?P<quoted>[^\"'“”]+)[\"'“”]|"
    r"(?P<plain>[^\"'“”\s，。；,;|]+?)(?=$|[\s，。；,;|]|的))",
    re.I,
)
_LOOKUP_STOP_VALUES = {"什么", "哪些", "哪家", "哪个", "多少", "谁"}
_AGGREGATE_INTENT = re.compile(
    r"有哪些|哪些|多少个|几个|数量|总数|清单|列出|列示|列表|全部|盘点|找到|筛选|统计"
)
_AGGREGATE_YEAR = re.compile(r"(?<!\d)(20\d{2})\s*年")


def _query_lookups(query: str) -> list[tuple[str, str]]:
    """从「项目名称为 9」「序号 9」这类明确表述中提取字段约束。"""

    out: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for match in _LOOKUP_QUERY.finditer(query or ""):
        field = match.group(1)
        value = (match.group("quoted") or match.group("plain") or "").strip()
        for suffix in ("的相关信息", "的信息", "的资料", "的记录", "的情况", "的内容"):
            if value.endswith(suffix):
                value = value[:-len(suffix)]
                break
        if not value or value in _LOOKUP_STOP_VALUES:
            continue
        item = (field, value)
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _has_exact_field(text: str, field: str, value: str) -> bool:
    return re.search(
        rf"(?:^|[ |]){re.escape(field)}={re.escape(value)}(?=$| [|])",
        text or "",
    ) is not None


def _field_value(text: str, field: str, default: str = "") -> str:
    """从键值化表格记录中取一个字段的展示值。"""

    match = re.search(
        rf"(?:^|[ |]){re.escape(field)}[=：]([^|]*?)(?: \||$)",
        text or "",
    )
    return match.group(1).strip() if match else default


def _aggregate_fields(text: str, primary: str) -> list[str]:
    fields = ["项目名称", primary]
    amount_field = "已退出金额" if primary == "退出时间" else "投资金额（万元）"
    for hint, name in (
        ("金额", amount_field),
        ("行业", "行业"),
        ("余额", "目前余额"),
        ("收益情况", "收益情况(万元）"),
        ("IRR", "IRR"),
        ("退出时间", "退出时间"),
        ("延期", "延期情况"),
        ("涉诉", "涉诉情况"),
    ):
        if hint.lower() in text.lower() and name not in fields:
            fields.append(name)
    return fields


def _query_aggregate(query: str) -> Optional[dict]:
    """识别「某年投资/退出项目有哪些」这类需要完整枚举的查询。"""

    text = query or ""
    has_intent = bool(_AGGREGATE_INTENT.search(text))
    bare_listing = text.strip().endswith("项目") and bool(
        re.search(r"投资|退出", text)
    )
    if not has_intent and not bare_listing:
        return None
    year_match = _AGGREGATE_YEAR.search(text)
    if not year_match:
        return None
    if re.search(r"投资.{0,16}项目|项目.{0,16}投资|投了", text):
        field = "投资时间"
    elif "退出" in text:
        field = "退出时间"
    else:
        return None
    return {
        "field": field,
        "year": year_match.group(1),
        "op": "year",
        "fields": _aggregate_fields(text, field),
    }


def _query_categorical_aggregate(con: sqlite3.Connection, query: str,
                                 extra: str, params: list) -> Optional[dict]:
    """从库内已知行业值中识别「半导体材料项目」这类完整枚举条件。"""

    text = query or ""
    if not _AGGREGATE_INTENT.search(text) or "项目" not in text:
        return None
    rows = con.execute(
        "SELECT c.text FROM chunks c JOIN documents d ON d.id = c.doc_id "
        f"WHERE c.kind='table' AND instr(c.text, '行业=') > 0{extra} LIMIT 5000",
        [*params],
    ).fetchall()
    industries = {
        match.strip()
        for (body,) in rows
        for match in re.findall(r"(?:^|[ |])行业=([^|]+?)(?= \||$)", body or "")
        if match.strip()
    }
    matches = sorted((value for value in industries if value in text), key=len, reverse=True)
    if not matches:
        return None
    value = matches[0]
    return {
        "field": "行业",
        "value": value,
        "year": "",
        "op": "equals",
        "fields": _aggregate_fields(text, "行业"),
    }


def _aggregate_candidates(con: sqlite3.Connection, aggregate: Optional[dict],
                          extra: str, params: list) -> list[tuple]:
    """精确筛选某个年份的全部表格记录，不受 Top-K 与向量排序限制。"""

    if not aggregate:
        return []
    field = aggregate["field"]
    value = aggregate["value"] if aggregate.get("op") == "equals" else aggregate["year"]
    sql = (
        "SELECT c.id, c.chunk_id, c.text, c.section, c.kind, d.path, d.title,"
        " 0.0 AS score, c.doc_id, c.seq "
        "FROM fts JOIN chunks c ON c.id = fts.rowid JOIN documents d ON d.id = c.doc_id "
        f"WHERE c.kind='table' AND instr(c.text, ?) > 0{extra}"
        " ORDER BY c.doc_id, c.seq LIMIT 500"
    )
    needle = f"{field}={value}"
    rows = con.execute(
        sql.replace(
            "WHERE c.kind='table'",
            "WHERE c.kind='table' AND d.kind IN ('xlsx','xlsm','xltx','csv','tsv')",
        ),
        [needle, *params],
    ).fetchall()
    if aggregate.get("op") == "equals":
        pattern = re.compile(
            rf"(?:^|[ |]){re.escape(field)}={re.escape(value)}(?=$| [|])"
        )
    else:
        pattern = re.compile(
            rf"(?:^|[ |]){re.escape(field)}={re.escape(value)}[-/]"
        )
    matches = [row for row in rows if pattern.search(row[2] or "")]
    if matches:
        return matches
    # 没有电子表格命中时，才把 Word/PPT 等文档里的表格作为兜底。
    rows = con.execute(sql, [needle, *params]).fetchall()
    return [row for row in rows if pattern.search(row[2] or "")]


def _exact_lookup_candidates(con: sqlite3.Connection, lookups: list[tuple[str, str]],
                             extra: str, params: list) -> list[tuple]:
    """按用户明确写出的键值查找记录，不受 BM25 OR 模式和向量融合影响。"""

    if not lookups:
        return []
    checks = " AND ".join("instr(c.text, ?) > 0" for _lookup in lookups)
    needles = [f"{field}={value}" for field, value in lookups]
    sql = (
        "SELECT c.id, c.chunk_id, c.text, c.section, c.kind, d.path, d.title,"
        " bm25(fts) AS score, c.doc_id, c.seq "
        "FROM fts JOIN chunks c ON c.id = fts.rowid JOIN documents d ON d.id = c.doc_id "
        f"WHERE {checks}{extra} ORDER BY c.doc_id, c.seq LIMIT 200"
    )
    rows = con.execute(sql, [*needles, *params]).fetchall()
    return [
        row for row in rows
        if all(_has_exact_field(row[2], field, value) for field, value in lookups)
    ]


def _filter_clause(kind: Optional[str]) -> tuple[str, list]:
    """业务过滤（SQL 层执行，先过滤再排序/打分）。"""

    where: list[str] = []
    params: list = []
    if kind:
        where.append("c.kind = ?")
        params.append(kind)
    return ((" AND " + " AND ".join(where)) if where else ""), params


def _bm25_candidates(con: sqlite3.Connection, seg: str, extra: str,
                     params: list, limit: int) -> tuple[list[tuple], str]:
    """BM25 召回：先 AND 精确匹配，无结果再放宽为 OR（保持原有行为）。"""

    sql = (
        "SELECT c.id, c.chunk_id, c.text, c.section, c.kind, d.path, d.title,"
        " bm25(fts) AS score, c.doc_id, c.seq "
        "FROM fts JOIN chunks c ON c.id = fts.rowid JOIN documents d ON d.id = c.doc_id "
        # bm25() 在同分时可能返回 -0.0，故补上稳定排序键
        f"WHERE fts MATCH ?{extra} ORDER BY score, c.kind='table' DESC, c.doc_id, c.seq LIMIT ?"
    )
    rows = con.execute(sql, [_match_query(seg, "and"), *params, limit]).fetchall()
    if rows:
        return rows, "and"
    # 放宽为 OR 时不改词元，只是这一路在 RRF 里会降权（见 _fuse_rrf 调用处）：
    # 实测（tests/kb_sweep.py）比"过滤单字虚词"更好——过滤会伤到纯关键词模式的语义召回
    # （语义 MRR 0.64→0.56），而降权不伤任何一列指标。
    rows = con.execute(sql, [_match_query(seg, "or"), *params, limit]).fetchall()
    return rows, "or"


def _vector_candidates(con: sqlite3.Connection, query: str, extra: str, params: list,
                       limit: int, cfg, min_score: float = 0.0) -> tuple[list[tuple], dict]:
    """向量召回：过滤后取候选向量 → 余弦相似度（向量已 L2 归一化，点积即余弦）。"""

    info = {"used": False, "reason": "", "scanned": 0, "top_k": limit,
            "min_score": min_score, "best_score": None}
    available, reason = embedding.available(cfg)
    if not available:
        info["reason"] = reason
        return [], info

    count = int(con.execute(
        "SELECT COUNT(*) FROM chunk_vectors v JOIN chunks c ON c.chunk_id = v.chunk_id"
        f" JOIN documents d ON d.id = c.doc_id WHERE v.model_key = ?{extra}",
        [cfg.model_key, *params]).fetchone()[0])
    if count == 0:
        info["reason"] = "没有属于当前模型的向量（需先重建向量索引）"
        return [], info
    if count > cfg.max_scan:
        info["reason"] = (f"候选向量 {count} 条超过暴力检索上限 {cfg.max_scan}"
                          "（KB_VECTOR_MAX_SCAN），本次跳过向量召回")
        return [], info

    rows = con.execute(
        "SELECT c.id, c.chunk_id, c.text, c.section, c.kind, d.path, d.title,"
        " v.vec, v.dim, c.doc_id, c.seq "
        "FROM chunk_vectors v JOIN chunks c ON c.chunk_id = v.chunk_id"
        " JOIN documents d ON d.id = c.doc_id "
        f"WHERE v.model_key = ?{extra} ORDER BY c.doc_id, c.seq",
        [cfg.model_key, *params]).fetchall()
    if not rows:
        info["reason"] = "向量候选为空"
        return [], info

    dims = {int(row[8]) for row in rows}
    if len(dims) != 1 or 0 in dims:
        info["reason"] = f"向量维度不一致（{sorted(dims)}），索引可能损坏：请执行 kb.reindex_vectors(force=True)"
        return [], info

    import numpy as np

    dim = dims.pop()
    if any(len(row[7]) != dim * 4 for row in rows):
        info["reason"] = "向量字节数与维度不符，索引已损坏：请执行 kb.reindex_vectors(force=True)"
        return [], info
    if len(rows) != count:  # 过滤条件与计数 SQL 不一致时宁可不动
        info["reason"] = "向量候选计数不一致，跳过向量召回以保证权限过滤正确"
        return [], info
    matrix = np.frombuffer(b"".join(row[7] for row in rows), dtype="float32").reshape(len(rows), dim)
    query_vector = embedding.embed_query(query, cfg)[0]
    if query_vector.shape[0] != dim:
        info["reason"] = f"查询向量维度 {query_vector.shape[0]} 与库内 {dim} 不一致：请重建向量索引"
        return [], info
    scores = matrix @ np.asarray(query_vector, dtype="float32")
    ranking = np.argsort(-scores, kind="stable")  # 稳定排序：同分保持 doc_id/seq 次序
    info["best_score"] = round(float(scores[ranking[0]]), 4)
    if min_score > 0:
        ranking = np.array([i for i in ranking if float(scores[i]) >= min_score], dtype=int)
        if ranking.size == 0:
            info["reason"] = (f"最高相似度 {info['best_score']} 低于阈值 "
                              f"KB_VECTOR_MIN_SCORE={min_score}")
            return [], info
    order = ranking[:limit]
    info.update(used=True, reason="", scanned=len(rows))
    return [(rows[i], float(scores[i])) for i in order], info


def _fuse_rrf(rankings: dict[str, list], rrf_k: int,
              weights: Optional[dict] = None) -> tuple[list[tuple], dict]:
    """RRF（倒数排名融合）：score = Σ 1/(k + rank)，排名从 1 开始。

    不做「BM25 分值 + 余弦相似度」的直接相加（量纲不一致）。
    ``weights`` 可对某一路加权（默认都是 1.0；精确匹配明显吃亏时才调，且要有对照数据）。
    """

    weights = weights or {}
    scores: dict[int, float] = {}
    for name, rank_list in rankings.items():
        weight = float(weights.get(name, 1.0))
        if weight <= 0:
            continue
        for rank, key in enumerate(rank_list, start=1):
            scores[key] = scores.get(key, 0.0) + weight / (rrf_k + rank)
    return sorted(scores.items(), key=lambda item: -item[1]), scores


def search(query: str, kb_dir: Path = DEFAULT_KB_DIR, top_k: int = 6,
           kind: Optional[str] = None, snippet_chars: int = 240,
           retrieval: Optional[str] = None, bm25_top_k: Optional[int] = None,
           vector_top_k: Optional[int] = None, rrf_k: Optional[int] = None) -> dict:
    """知识库检索：BM25（FTS5）+ 本地向量 + RRF 融合。

    ``retrieval``：``auto``（默认，按配置自动）｜``bm25``｜``vector``｜``hybrid``，
    便于做「单独 BM25 / 单独向量 / 混合」的对照实验。

    返回字段在原有 ``{query, mode, tokens, hits, kb_dir}`` 上新增
    ``retrieval`` / ``vector`` / ``warnings``；命中项新增 ``chunk_id`` /
    ``bm25_rank`` / ``vector_rank`` / ``bm25_score`` / ``vector_score``。
    ``score`` 在混合/向量模式下是 RRF（或余弦）分值，BM25 模式下仍是 BM25 分值。
    """

    seg = _seg_for_query(query)
    if not seg.strip():
        return {"query": query, "query_mode": "empty",
                "hits": [], "mode": "empty",
                "retrieval": "none", "warnings": ["查询为空"], "kb_dir": str(kb_dir)}

    cfg = retrieval_config()
    emb_cfg = cfg["embedding"]
    limit_bm25 = int(bm25_top_k or cfg["bm25_top_k"])
    limit_vector = int(vector_top_k or cfg["vector_top_k"])
    fusion_k = int(rrf_k or cfg["rrf_k"])
    want = (retrieval or "auto").strip().lower()
    if want not in ("auto", "bm25", "vector", "hybrid"):
        want = "auto"

    warnings: list[str] = []
    vector_info: dict = {"used": False, "reason": "", "ready": False, "coverage": 0.0,
                         "model": emb_cfg.model}
    hits: list[dict] = []
    mode = "and"

    con = _connect(Path(kb_dir))
    try:
        extra, params = _filter_clause(kind)
        lookups = _query_lookups(query)
        aggregate = _query_aggregate(query)
        if not aggregate:
            aggregate = _query_categorical_aggregate(con, query, extra, params)
        aggregate_rows = _aggregate_candidates(con, aggregate, extra, params)
        exact_rows = _exact_lookup_candidates(con, lookups, extra, params)

        bm25_rows: list[tuple] = []
        if want in ("auto", "bm25", "hybrid", "vector"):
            # BM25 总是算：混合模式下它是融合的一路；bm25/auto 降级时它就是全部。
            bm25_rows, mode = _bm25_candidates(con, seg, extra, params, limit_bm25)

        vector_rows: list[tuple] = []
        use_vector = want in ("auto", "hybrid", "vector")
        if not use_vector:
            vector_info["reason"] = f"本次显式只用 BM25（retrieval='{want}'）"
        if use_vector:
            total, current, _stored = _vector_counts(con, emb_cfg.model_key)
            vector_info["coverage"] = round(current / total, 4) if total else 0.0
            vector_info["chunks"] = total
            vector_info["vectors"] = current
            try:
                vector_rows, info = _vector_candidates(con, query, extra, params,
                                                       limit_vector, emb_cfg,
                                                       float(cfg["min_score"]))
                vector_info.update(info)
            except Exception as exc:  # noqa: BLE001 - 向量路径失败要显式记录
                vector_info["reason"] = f"向量召回异常：{type(exc).__name__}: {exc}"
                vector_rows = []
            vector_info["ready"] = bool(vector_rows)
            if not vector_rows:
                if want == "vector":
                    # 调用方显式只要向量召回：不悄悄换成 BM25，直接报可读错误。
                    raise embedding.EmbeddingUnavailable(
                        f"向量检索不可用：{vector_info['reason']}")
                if emb_cfg.fallback_to_bm25:
                    warnings.append(f"向量召回未生效：{vector_info['reason']}（已降级 BM25）")
                else:
                    warnings.append(f"向量召回未生效：{vector_info['reason']}"
                                    "（KB_VECTOR_FALLBACK_TO_BM25=0，结果仅含 BM25 召回）")
            elif current < total:
                warnings.append(
                    f"向量索引不完整：{current}/{total} 块有向量，向量召回只覆盖已入库部分"
                    "（可执行重建：kb.reindex_vectors）")

        # 真实采用的检索模式：显式指定的模式必须被尊重（否则"仅向量"的对照实验会被
        # BM25 悄悄污染），auto/hybrid 才做融合。
        if aggregate:
            actual = "exact"
        elif want == "vector":
            actual = "vector"
        elif want == "bm25":
            actual = "bm25"
        elif bm25_rows and vector_rows:
            actual = "hybrid"
        elif vector_rows:
            actual = "vector"
            warnings.append("关键词（BM25）本次没有命中，只用了向量召回")
        else:
            actual = "bm25"

        def _make_hit(text: str, section: str, chunk_kind: str, path: str, title: str,
                      chunk_id: str, *, score: float, bm25_rank: int | None,
                      vector_rank: int | None, bm25_score: float | None,
                      vector_score: float | None) -> dict:
            if bm25_rank and vector_rank:
                matched = "bm25+vector"
            else:
                matched = "bm25" if bm25_rank else ("vector" if vector_rank else "")
            return {
                "text": text[:snippet_chars] + ("…" if len(text) > snippet_chars else ""),
                "section": section or "",
                "kind": chunk_kind,
                "source": title or Path(path).name,
                "path": path,
                "chunk_id": chunk_id or "",
                "score": round(float(score), 6),
                "bm25_rank": bm25_rank,
                "vector_rank": vector_rank,
                "bm25_score": bm25_score,
                "vector_score": vector_score,
                "matched": matched,
            }

        bm25_rank = {row[0]: index for index, row in enumerate(bm25_rows, start=1)}
        vector_rank = {row[0][0]: index for index, row in enumerate(vector_rows, start=1)}
        bm25_record = {row[0]: row for row in bm25_rows}
        vector_record = {row[0][0]: row[0] for row in vector_rows}

        if aggregate:
            hits = [
                _make_hit(
                    row[2], row[3], row[4], row[5], row[6], row[1],
                    score=float(row[7]), bm25_rank=None, vector_rank=None,
                    bm25_score=None, vector_score=None,
                )
                for row in aggregate_rows
            ]
            for hit in hits:
                hit["exact_match"] = True
                hit["matched"] = "aggregate"
        elif actual == "vector":
            for row, cosine in vector_rows[:top_k]:
                hits.append(_make_hit(
                    row[2], row[3], row[4], row[5], row[6], row[1],
                    score=cosine, bm25_rank=None, vector_rank=vector_rank.get(row[0]),
                    bm25_score=None, vector_score=round(float(cosine), 4)))
        elif actual == "hybrid":
            vector_score = {row[0][0]: row[1] for row in vector_rows}
            rankings = {"bm25": [row[0] for row in bm25_rows],
                        "vector": [row[0][0] for row in vector_rows]}
            bm25_weight = float(cfg["bm25_weight"])
            if mode == "or":        # 放宽匹配：这一路降权（默认系数见 KB_RRF_BM25_OR_WEIGHT）
                bm25_weight *= float(cfg["bm25_or_weight"])
            fused, _scores = _fuse_rrf(rankings, fusion_k,
                                       {"bm25": bm25_weight, "vector": 1.0})
            bonus = float(cfg["exact_bonus"])
            needle = re.sub(r"\s+", "", (query or "")).casefold()
            fused_hits = []
            for key, score in fused:
                row = bm25_record.get(key) or vector_record.get(key)
                if row is None:
                    continue
                _cid, chunk_id, text, section, chunk_kind, path, title = row[:7]
                exact = bool(bonus and len(needle) >= 2
                             and needle in re.sub(r"\s+", "", text or "").casefold())
                fused_hits.append((
                    score + (bonus if exact else 0.0),
                    _make_hit(
                        text, section, chunk_kind, path, title, chunk_id,
                        score=score, bm25_rank=bm25_rank.get(key),
                        vector_rank=vector_rank.get(key),
                        bm25_score=(round(float(bm25_record[key][7]), 3)
                                    if key in bm25_record else None),
                        vector_score=(round(vector_score[key], 4)
                                      if key in vector_rank else None)),
                ))
            fused_hits.sort(key=lambda item: -item[0])
            hits = [item[1] for item in fused_hits[:top_k]]
        else:
            for index, row in enumerate(bm25_rows[:top_k], start=1):
                _cid, chunk_id, text, section, chunk_kind, path, title, score = row[:8]
                hits.append(_make_hit(
                    text, section, chunk_kind, path, title, chunk_id,
                    score=score, bm25_rank=index, vector_rank=None,
                    bm25_score=round(float(score), 3), vector_score=None))

        if exact_rows:
            exact_ids = {row[1] for row in exact_rows}
            ranked_exact: list[dict] = []
            vector_score = {row[0][0]: row[1] for row in vector_rows}
            for row in exact_rows[:top_k]:
                current = next(
                    (hit for hit in hits if hit.get("chunk_id") == row[1]),
                    None,
                )
                if current is None:
                    current = _make_hit(
                        row[2], row[3], row[4], row[5], row[6], row[1],
                        score=1.0,
                        bm25_rank=bm25_rank.get(row[0]),
                        vector_rank=vector_rank.get(row[0]),
                        bm25_score=round(float(row[7]), 3),
                        vector_score=(round(vector_score[row[0]], 4)
                                      if row[0] in vector_score else None),
                    )
                current["exact_match"] = True
                current["matched"] = "exact"
                ranked_exact.append(current)
            hits = ranked_exact + [
                hit for hit in hits if hit.get("chunk_id") not in exact_ids
            ]
            hits = hits[:top_k]
    finally:
        con.close()

    return {
        "query": query,
        "query_mode": "rag",
        "mode": mode,
        "tokens": seg.split()[:12],
        "hits": hits,
        "retrieval": actual,
        "bm25_mode": mode,
        "vector": vector_info,
        "lookups": [{"field": field, "value": value} for field, value in lookups],
        "aggregate": ({
            "field": aggregate["field"],
            "value": aggregate.get("value", ""),
            "year": aggregate["year"],
            "op": aggregate.get("op", "year"),
            "source_kind": (
                "spreadsheet"
                if aggregate_rows and all(
                    Path(row[5]).suffix.lower() in {
                        ".xlsx", ".xlsm", ".xltx", ".csv", ".tsv"
                    }
                    for row in aggregate_rows
                ) else "document"
            ),
            "fields": aggregate.get("fields") or ["项目名称", aggregate["field"]],
            "count": len(hits),
        } if aggregate else None),
        "warnings": warnings,
        "kb_dir": str(kb_dir),
    }


def structured_query(con: sqlite3.Connection, question: str) -> dict | None:
    """Plan and execute a structured spreadsheet query when possible."""

    source_ids = [
        int(row[0]) for row in con.execute(
            "SELECT id FROM table_sources ORDER BY id").fetchall()
    ]
    if not source_ids:
        return None
    plan = table_query.plan_query(con, question, source_ids)
    if plan is None:
        plan = table_query.plan_query_with_llm(con, question, source_ids)
    if plan is None:
        return None
    try:
        result = table_query.execute_plan(con, plan)
    except ValueError:
        return None
    hits: list[dict] = []
    for row in result.rows:
        visible = {key: value for key, value in row.items()
                   if not key.startswith("_")}
        text = "；".join(f"{key}：{value}" for key, value in visible.items())
        hits.append({
            "text": text,
            "section": "structured",
            "kind": "structured",
            "source": row.get("_title", ""),
            "path": row.get("_path", ""),
            "chunk_id": row.get("_record_hash", ""),
            "record_hash": row.get("_record_hash", ""),
            "table_key": row.get("_table_key", ""),
            "row_number": row.get("_row_number"),
            "score": 1.0,
            "bm25_rank": None,
            "vector_rank": None,
            "exact_match": True,
            "matched": "structured",
        })
    primary = plan.filters[0]
    aggregate = {
        "field": primary.column,
        "value": primary.value,
        "year": str(primary.value) if primary.op == "year" else "",
        "op": primary.op,
        "source_kind": "spreadsheet",
        "fields": list(plan.select),
        "count": result.count,
    }
    return {
        "query": question,
        "query_mode": "structured",
        "mode": "structured",
        "tokens": [],
        "hits": hits,
        "aggregate": aggregate,
        "lookups": [
            {"field": item.column, "value": item.value}
            for item in plan.filters
        ],
        "plan_explanation": [
            f"{item.column} {item.op} {item.value}"
            for item in plan.filters
        ],
        "retrieval": "exact",
        "bm25_mode": "",
        "vector": {"enabled": False, "used": False, "reason": "结构化查询"},
        "warnings": [],
        "record_keys": result.record_keys,
        "truncated": result.truncated,
    }


def _merge_structured_results(results: list[tuple[dict, dict]]) -> dict:
    first_item, first = results[0]
    if len(results) == 1:
        out = dict(first)
        out["hits"] = [dict(hit, project=first_item["name"])
                       for hit in first.get("hits") or []]
        out["scope"] = first_item["name"]
        out["projects"] = 1
        out["kb_dir"] = first_item["dir"]
        return out

    seen_keys: set[tuple] = set()
    seen_hits: set[tuple] = set()
    hits: list[dict] = []
    warnings: list[str] = []
    for item, result in results:
        warnings.extend(result.get("warnings") or [])
        for key in result.get("record_keys") or []:
            if key not in seen_keys:
                seen_keys.add(key)
        for hit in result.get("hits") or []:
            identity = (
                hit.get("source") or "",
                hit.get("table_key") or "",
                hit.get("record_hash") or "",
            )
            if identity in seen_hits:
                continue
            seen_hits.add(identity)
            hits.append(dict(hit, project=item["name"]))

    aggregate = dict(first["aggregate"])
    aggregate["count"] = len(seen_keys)
    return {
        **first,
        "hits": hits,
        "aggregate": aggregate,
        "warnings": warnings,
        "scope": "全部",
        "projects": len(results),
        "kb_dir": str(Path(first_item["dir"]).parent.parent),
    }


def _scope_targets(kb_root: Path, scope: str = "") -> list[dict]:
    """scope → 要检索的知识库目录列表。空 scope = 全部分类。"""

    root = Path(kb_root)
    projects = list_projects(root)
    if projects:
        wanted = (scope or "").strip()
        if not wanted:
            return projects
        return [p for p in projects if p["name"] == wanted or p["key"] == wanted]
    # 没有分类目录时：kb_root 本身就是一个知识库（老版本 / 单库用法）
    return [{"name": project_name(root) if (root / "name.txt").exists() else "",
             "key": "", "dir": str(root)}]


def _period_prefix(period: str) -> str:
    """2025-06-30 → 2025-06；用于兼容只标到月份的报表。"""

    parts = (period or "").split("-")
    if len(parts) >= 2:
        return "-".join(parts[:2])
    return period or ""


def period_table_hits(query: str, kb_root: Path = DEFAULT_KB_DIR, scope: str = "",
                      limit: int = 500, *, scan_all: bool = False) -> dict:
    """按期间或报表类型整表取回表格行，不参与 Top-K 相似度排序。

    这是报表数据的完整性保障：点名期间时取回该期间的全部报表行，点名报表类型
    时取回该类型；``scan_all`` 用于比较/分析类问题，在没有显式类型时扫描全部
    已入库财务报表行。查询措辞不参与报表类型推断。
    """

    root = Path(kb_root)
    periods = query_periods(query)
    report_types = query_report_types(query)
    prefixes = list(dict.fromkeys(_period_prefix(item) for item in periods if item))
    result = {
        "query": query,
        "periods": periods,
        "report_types": report_types,
        "hits": [],
        "coverage": {prefix: 0 for prefix in prefixes},
        "warnings": [],
        "limit": max(1, int(limit)),
        "truncated": False,
        "scan_all": bool(scan_all),
    }
    if not prefixes and not report_types and not scan_all:
        return result

    targets = _scope_targets(root, scope)
    if not targets:
        result["warnings"].append(f"没有找到知识库分类「{scope}」")
        return result

    seen: set[tuple[str, str]] = set()
    discovered_periods: set[str] = set()
    for item in targets:
        con = _connect(Path(item["dir"]))
        try:
            where = ["c.kind='table'"]
            params: list[str] = []
            if prefixes:
                period_clause = " OR ".join(
                    "instr(c.text, ?) > 0" for _prefix in prefixes)
                where.append(f"({period_clause})")
                params.extend(f"报表日期={prefix}" for prefix in prefixes)
            if report_types:
                report_clause = " OR ".join(
                    "instr(c.text, ?) > 0" for _name in report_types)
                where.append(f"({report_clause})")
                params.extend(f"报表类型={name}" for name in report_types)
            if not prefixes and not report_types:
                # 没有期间和类型约束时，只接受入库时已标注为财务报表的表格行。
                where.append(
                    "(instr(c.text, '报表类型=') > 0 OR instr(c.text, '报表日期=') > 0)")
            rows = con.execute(
                "SELECT c.id, c.chunk_id, c.text, c.section, c.kind,"
                " d.path, d.title, c.doc_id, c.seq "
                "FROM chunks c JOIN documents d ON d.id=c.doc_id "
                f"WHERE {' AND '.join(where)} "
                "ORDER BY c.doc_id, c.seq LIMIT ?",
                [*params, max(1, int(limit))],
            ).fetchall()
            if len(rows) >= max(1, int(limit)):
                result["truncated"] = True
        finally:
            con.close()

        for _cid, chunk_id, text, section, kind, path, title, _doc_id, _seq in rows:
            identity = (str(path), str(chunk_id or text[:80]))
            if identity in seen:
                continue
            seen.add(identity)
            period_match = re.search(
                r"报表日期=(\d{4}-\d{2}(?:-\d{2})?)", text or "")
            actual_period = period_match.group(1) if period_match else ""
            if actual_period:
                discovered_periods.add(actual_period)
            actual_prefix = _period_prefix(actual_period)
            if actual_prefix and not prefixes:
                result["coverage"].setdefault(actual_prefix, 0)
            hit_period = ""
            for prefix in (prefixes or list(result["coverage"])):
                if f"报表日期={prefix}" in (text or ""):
                    hit_period = prefix
                    result["coverage"][prefix] = result["coverage"].get(prefix, 0) + 1
                    break
            result["hits"].append({
                "text": text,
                "section": section or "",
                "kind": kind,
                "source": title or Path(path).name,
                "path": path,
                "chunk_id": chunk_id or "",
                "score": 1.0,
                "bm25_rank": None,
                "vector_rank": None,
                "bm25_score": None,
                "vector_score": None,
                "matched": "table_scan",
                "exact_match": True,
                "table_scan": True,
                "period": hit_period,
                "project": item["name"],
            })

    if not periods and discovered_periods:
        ordered_periods = sorted(discovered_periods)
        result["periods"] = [
            period for period in ordered_periods
            if not any(
                other != period
                and other.startswith(period + "-")
                and len(other) > len(period)
                for other in ordered_periods
            )
        ]

    for prefix, count in result["coverage"].items():
        if not count:
            result["warnings"].append(
                f"整表扫描未找到 {prefix} 的报表行，请确认该期间是否已入库")
    if result["truncated"]:
        result["warnings"].append(
            f"整表扫描达到 {result['limit']} 行上限，部分表格行可能未纳入上下文")
    return result


def _merge_vector_info(blocks: list[dict]) -> dict:
    chunks = sum(int(block.get("chunks") or 0) for block in blocks)
    vectors = sum(int(block.get("vectors") or 0) for block in blocks)
    return {
        "enabled": all(bool(b.get("enabled", True)) for b in blocks) if blocks else True,
        "used": any(bool(b.get("used")) for b in blocks),
        "ready": all(bool(b.get("ready")) for b in blocks) if blocks else False,
        "coverage": round(vectors / chunks, 4) if chunks else 1.0,
        "chunks": chunks,
        "vectors": vectors,
        "pending": sum(int(b.get("pending") or 0) for b in blocks),
        "model": next((b.get("model") for b in blocks if b.get("model")), ""),
        "reason": next((b.get("reason") for b in blocks if b.get("reason")), ""),
        "last_error": next((b.get("last_error") for b in blocks if b.get("last_error")), ""),
        "dim": next((b.get("dim") for b in blocks if b.get("dim")), None),
    }


def search_scope(query: str, kb_root: Path = DEFAULT_KB_DIR, scope: str = "",
                 top_k: int = 6, **kwargs) -> dict:
    """按分类检索：``scope`` 为空 = 全局搜索（所有分类），否则只搜该分类。

    每个分类是独立的 SQLite 库，全局搜索对各自的召回结果做二次 RRF 融合，
    避免不同库里量纲不同的分值直接相加。
    """

    root = Path(kb_root)
    targets = _scope_targets(root, scope)
    scope_label = (scope or "").strip()
    if not targets:
        return {
            "query": query, "query_mode": "empty",
            "mode": "empty", "tokens": [], "hits": [],
            "retrieval": "none", "bm25_mode": "", "vector": {},
            "warnings": [f"没有找到知识库分类「{scope_label}」"],
            "kb_dir": str(root), "scope": scope_label, "projects": 0,
        }

    if not kwargs.get("kind") or kwargs.get("kind") == "table":
        structured_results: list[tuple[dict, dict]] = []
        for item in targets:
            con = _connect(Path(item["dir"]))
            try:
                result = structured_query(con, query)
            finally:
                con.close()
            if result is not None:
                structured_results.append((item, result))
        if structured_results and all(
                result.get("query_mode") == "structured"
                for _item, result in structured_results):
            return _merge_structured_results(structured_results)

    want = max(1, int(top_k))
    aggregate_query = _query_aggregate(query)
    enumeration_query = bool(
        aggregate_query or (_AGGREGATE_INTENT.search(query or "") and "项目" in (query or ""))
    )
    result_limit = 500 if enumeration_query else want
    results: list[tuple[dict, dict]] = []
    warnings: list[str] = []
    for item in targets:
        try:
            result = search(query, kb_dir=Path(item["dir"]), top_k=want, **kwargs)
        except Exception as exc:  # noqa: BLE001 - 单个分类失败不应拖垮全局搜索
            explicit_vector = str(kwargs.get("retrieval") or "").strip().lower() == "vector"
            if len(targets) == 1 or explicit_vector:
                # 显式"仅向量"是用户的明确要求：任何分类不可用都要如实报错，不静默降级
                raise
            warnings.append(f"【{item['name']}】检索失败：{type(exc).__name__}: {exc}")
            continue
        results.append((item, result))

    if not results:
        return {
            "query": query, "query_mode": "empty",
            "mode": "empty", "tokens": [], "hits": [],
            "retrieval": "none", "bm25_mode": "", "vector": {},
            "warnings": warnings or ["没有可检索的知识库"],
            "kb_dir": str(root), "scope": scope_label or "全部", "projects": 0,
        }

    aggregate_results = [result for _item, result in results
                         if result.get("aggregate")]
    if aggregate_results and any(
            result["aggregate"].get("source_kind") == "spreadsheet"
            for result in aggregate_results):
        results = [
            (item, result) for item, result in results
            if (result.get("aggregate") or {}).get("source_kind") == "spreadsheet"
        ]

    if len(results) == 1:
        item, result = results[0]
        out = dict(result)
        out["hits"] = [dict(hit, project=item["name"]) for hit in result.get("hits", [])]
        out["scope"] = item["name"]
        out["projects"] = 1
        out["warnings"] = warnings + list(result.get("warnings") or [])
        return out

    fusion_k = int(kwargs.get("rrf_k") or retrieval_config()["rrf_k"])
    fused: dict[tuple, float] = {}
    store: dict[tuple, dict] = {}
    seen_aggregate: set[tuple] = set()
    for item, result in results:
        result_aggregate = result.get("aggregate")
        effective_rank = 0
        for raw_rank, hit in enumerate(result.get("hits") or [], start=1):
            if result_aggregate:
                text = hit.get("text") or ""
                identity = (
                    hit.get("source") or Path(hit.get("path", "")).name,
                    hit.get("section") or "",
                    _field_value(text, "项目名称"),
                    _field_value(text, result_aggregate["field"]),
                )
                if identity in seen_aggregate:
                    continue
                seen_aggregate.add(identity)
                key = ("aggregate", *identity)
                effective_rank += 1
                rank = effective_rank
            else:
                key = (item["name"], hit.get("chunk_id") or hit.get("path") or
                       (hit.get("text") or "")[:80])
                rank = raw_rank
            fused[key] = fused.get(key, 0.0) + 1.0 / (fusion_k + rank)
            if key not in store:
                store[key] = dict(hit, project=item["name"])
        for warning in result.get("warnings") or []:
            warnings.append(f"【{item['name']}】{warning}")

    hits: list[dict] = []
    for key, score in sorted(
            fused.items(),
            key=lambda pair: (not store[pair[0]].get("exact_match"), -pair[1])):
        if len(hits) >= result_limit:
            break
        hit = store[key]
        hit["kb_score"] = hit.get("score")
        hit["score"] = round(score, 6)
        hits.append(hit)

    modes = {result.get("retrieval") for _item, result in results
             if result.get("retrieval")}
    if modes == {"exact"}:
        actual = "exact"
    elif modes == {"bm25"}:
        actual = "bm25"
    elif modes == {"vector"}:
        actual = "vector"
    else:
        actual = "hybrid"

    first = results[0][1]
    aggregates = [result.get("aggregate") for _item, result in results
                  if result.get("aggregate")]
    aggregate = ({
        "field": aggregates[0]["field"],
        "value": aggregates[0].get("value", ""),
        "year": aggregates[0]["year"],
        "op": aggregates[0].get("op", "year"),
        "source_kind": aggregates[0].get("source_kind", ""),
        "fields": aggregates[0].get("fields") or
                  ["项目名称", aggregates[0]["field"]],
        "count": len(hits),
    } if aggregates else None)
    return {
        "query": query,
        "query_mode": first.get("query_mode", "rag"),
        "mode": first.get("mode", "and"),
        "tokens": first.get("tokens", []),
        "hits": hits,
        "aggregate": aggregate,
        "retrieval": actual,
        "bm25_mode": "or" if any(
            result.get("bm25_mode") == "or" for _item, result in results) else "and",
        "vector": _merge_vector_info([result.get("vector") or {} for _item, result in results]),
        "warnings": warnings,
        "kb_dir": str(root),
        "scope": scope_label or "全部",
        "projects": len(results),
    }


def stats(kb_dir: Path = DEFAULT_KB_DIR) -> dict:
    """知识库概览：文档数 / 块数 / 各类型分布 / 向量索引状态。"""

    con = _connect(Path(kb_dir))
    try:
        docs = con.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
        chunks = con.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
        kinds = dict(con.execute("SELECT kind, COUNT(*) FROM chunks GROUP BY kind").fetchall())
        table_count, table_rows = con.execute(
            "SELECT COUNT(*), COALESCE(SUM(record_count),0) FROM table_sources"
        ).fetchone()
        files = [
            {"title": row[0], "path": row[1], "kind": row[2],
             "indexed_at": row[3], "note": row[4], "tables": row[5]}
            for row in con.execute(
                "SELECT d.title, d.path, d.kind, d.indexed_at, d.note,"
                " (SELECT COUNT(*) FROM table_sources ts WHERE ts.doc_id=d.id)"
                " FROM documents d ORDER BY d.title")
        ]
    finally:
        con.close()
    return {"documents": docs, "chunks": chunks, "by_kind": kinds, "files": files,
            "tables": int(table_count or 0), "table_rows": int(table_rows or 0),
            "vector": vector_status(kb_dir), "kb_dir": str(kb_dir)}


def overview(kb_root: Path = DEFAULT_KB_DIR) -> dict:
    """全部知识库的汇总视图：按分类聚合文档/块/向量与文件列表。"""

    root = Path(kb_root)
    projects = list_projects(root)
    if not projects:
        if (root / "index.db").exists():
            data = stats(root)
            data["projects"] = []
            data["mode"] = "single"
            return data
        cfg = embedding.config()
        return {
            "documents": 0, "chunks": 0, "by_kind": {}, "files": [],
            "projects": [], "mode": "projects",
            "tables": 0, "table_rows": 0,
            "vector": {"enabled": cfg.enabled, "ready": True, "coverage": 1.0,
                       "vectors": 0, "chunks": 0, "pending": 0, "model": cfg.model,
                       "dim": None, "reason": "知识库还是空的：上传文件入库时会自动生成向量"},
            "kb_dir": str(root),
        }

    documents = chunks = tables = table_rows = 0
    kinds: dict[str, int] = {}
    files: list[dict] = []
    vectors: list[dict] = []
    for item in projects:
        data = stats(Path(item["dir"]))
        item["documents"] = data["documents"]
        item["chunks"] = data["chunks"]
        item["tables"] = data.get("tables", 0)
        item["table_rows"] = data.get("table_rows", 0)
        documents += data["documents"]
        chunks += data["chunks"]
        tables += int(data.get("tables") or 0)
        table_rows += int(data.get("table_rows") or 0)
        for kind, count in (data.get("by_kind") or {}).items():
            kinds[kind] = kinds.get(kind, 0) + int(count)
        for entry in data.get("files") or []:
            files.append(dict(entry, project=item["name"], project_key=item["key"]))
        vectors.append(data.get("vector") or {})
    files.sort(key=lambda entry: (entry.get("project", ""), entry.get("title", "")))
    return {
        "documents": documents, "chunks": chunks, "by_kind": kinds, "files": files,
        "tables": tables, "table_rows": table_rows,
        "projects": projects, "mode": "projects",
        "vector": _merge_vector_info(vectors),
        "kb_dir": str(root),
    }


def _is_within(path: Path, base: Path) -> bool:
    try:
        Path(path).resolve().relative_to(Path(base).resolve())
        return True
    except (ValueError, OSError):
        return False


def _place_material(src: Path, dest_dir: Path, *, move: bool = True) -> Path:
    """把原始文件放进分类的 materials/；重名时加序号，绝不覆盖。

    ``move=False`` 时只复制：老库里的绝对路径可能指向本目录之外（例如在数据库
    副本上做迁移），那种文件不能搬走，否则会把真实资料挪进临时目录。
    """

    dest_dir.mkdir(parents=True, exist_ok=True)
    target = dest_dir / src.name
    if src.resolve() == target.resolve():
        return target
    index = 1
    while target.exists():
        index += 1
        target = dest_dir / f"{src.stem} ({index}){src.suffix}"
    if move:
        shutil.move(str(src), str(target))
    else:
        shutil.copy2(src, target)
    return target


def _move_material(src: Path, dest_dir: Path) -> Path:
    """把文件搬进分类的 materials/（仅用于确认过在库目录内的文件）。"""

    return _place_material(src, dest_dir, move=True)


def migrate_legacy(kb_root: Path = DEFAULT_KB_DIR, log=None) -> dict:
    """把老版单库（kb/index.db 里按 project 字段分组）拆成分类知识库。

    幂等：迁移完把旧库改名备份（index.db.migrated-<时间>），下次调用直接跳过。
    已有的 BM25 索引与向量按行复制，不重新解析、不重算向量。
    """

    emit = log or (lambda _message: None)
    root = Path(kb_root)
    legacy = root / "index.db"
    if not legacy.is_file():
        return {"migrated": False, "reason": "没有旧版单库"}

    con = sqlite3.connect(legacy)
    con.row_factory = sqlite3.Row
    try:
        _migrate(con)
        cols = {row[1] for row in con.execute("PRAGMA table_info(documents)")}
        if "path" not in cols:
            return {"migrated": False, "reason": "旧库结构不完整"}
        proj = "COALESCE(project,'')" if "project" in cols else "''"
        rows = con.execute(
            "SELECT id, path, title, kind, size, mtime, hash, owner, note, indexed_at, parser,"
            f" {proj} AS project FROM documents").fetchall()
        if not rows:
            return {"migrated": False, "reason": "旧库没有文档"}

        groups: dict[str, list[sqlite3.Row]] = {}
        for row in rows:
            groups.setdefault((row["project"] or "").strip() or UNCATEGORIZED, []).append(row)

        meta = {row[0]: row[1] for row in con.execute("SELECT key, value FROM embedding_meta")}
        copied = 0
        project_hashes: dict[str, Path] = {}
        for name, docs in groups.items():
            dest = ensure_project(root, name)
            dest_con = _connect(dest)
            try:
                if meta:
                    _set_meta(dest_con, meta)
                for doc in docs:
                    src = Path(doc["path"])
                    target = src
                    if src.is_file():
                        target = _place_material(
                            src, dest / MATERIALS_DIRNAME,
                            move=_is_within(src, root / MATERIALS_DIRNAME),
                        )
                        try:
                            project_hashes.setdefault(_hash(target), dest)
                        except OSError:
                            pass
                    cur = dest_con.execute(
                        "INSERT INTO documents(path,title,kind,size,mtime,hash,owner,note,"
                        "indexed_at,parser) VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (str(target.resolve()) if target.exists() else str(src),
                         doc["title"], doc["kind"], doc["size"], doc["mtime"], doc["hash"],
                         doc["owner"], doc["note"], doc["indexed_at"], doc["parser"]),
                    )
                    doc_id = int(cur.lastrowid)
                    for chunk in con.execute(
                            "SELECT seq, section, kind, text, chunk_id FROM chunks"
                            " WHERE doc_id=? ORDER BY seq", (doc["id"],)).fetchall():
                        chunk_cur = dest_con.execute(
                            "INSERT INTO chunks(doc_id,seq,section,kind,text,chunk_id)"
                            " VALUES(?,?,?,?,?,?)",
                            (doc_id, chunk["seq"], chunk["section"], chunk["kind"],
                             chunk["text"], chunk["chunk_id"]),
                        )
                        dest_con.execute(
                            "INSERT INTO fts(rowid, seg) VALUES(?,?)",
                            (int(chunk_cur.lastrowid),
                             _seg_for_index(f"{chunk['section'] or ''} {chunk['text'] or ''}")),
                        )
                        vector = con.execute(
                            "SELECT model_key,dim,vec,created_at,updated_at"
                            " FROM chunk_vectors WHERE chunk_id=?",
                            (chunk["chunk_id"],),
                        ).fetchone()
                        if vector:
                            dest_con.execute(
                                "INSERT OR REPLACE INTO chunk_vectors"
                                "(chunk_id,doc_id,model_key,dim,vec,created_at,updated_at)"
                                " VALUES(?,?,?,?,?,?,?)",
                                (chunk["chunk_id"], doc_id, vector["model_key"],
                                 vector["dim"], vector["vec"], vector["created_at"],
                                 vector["updated_at"]),
                            )
                    copied += 1
                dest_con.commit()
            finally:
                dest_con.close()
            emit(f"        分类「{name}」：{len(docs)} 个文件")
    finally:
        con.close()

    # 旧 materials/ 里没被索引过的残留文件 → 归入「未分类」并补索引
    legacy_materials = root / MATERIALS_DIRNAME
    leftovers = [p for p in legacy_materials.glob("*") if p.is_file()] if legacy_materials.is_dir() else []
    if leftovers:
        seen_hashes: set[str] = set(project_hashes)
        default_dest: Optional[Path] = None

        def uncategorized() -> Path:
            nonlocal default_dest
            if default_dest is None:
                default_dest = ensure_project(root, UNCATEGORIZED)
            return default_dest

        fresh: list[str] = []
        for path in leftovers:
            try:
                digest = _hash(path)
            except OSError:
                continue
            owner = project_hashes.get(digest)
            if digest in seen_hashes:
                # 内容与已入库文件完全一致（常见于重复上传产生的 "x (2).pdf"）
                # 文件跟着原文件归到同一分类并保留，但不再建一份重复索引，
                # 避免检索结果里出现两条一模一样的原文
                target = _move_material(path, (owner or uncategorized()) / MATERIALS_DIRNAME)
                emit(f"        跳过重复文件 {target.name}（与已入库文件内容相同）")
                continue
            target = _move_material(path, uncategorized() / MATERIALS_DIRNAME)
            seen_hashes.add(digest)
            fresh.append(str(target))
        if fresh:
            index(fresh, kb_dir=uncategorized(), log=emit)

    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup = root / f"index.db.migrated-{stamp}"
    legacy.rename(backup)
    for suffix in ("-wal", "-shm"):
        sidecar = root / f"index.db{suffix}"
        if sidecar.exists():
            sidecar.unlink()
    try:
        legacy_materials.rmdir()
    except OSError:
        pass
    emit(f"        旧库已备份为 {backup.name}")
    return {"migrated": True, "documents": copied, "projects": sorted(groups),
            "backup": str(backup)}


def _main(argv: Optional[list[str]] = None) -> int:
    """运维入口：查看状态 / 重建向量索引（不索引新文件）。

        python -m comps_agent.kb --status            # 知识库 + 向量索引状态
        python -m comps_agent.kb --rebuild-vectors   # 只补缺失/过期的向量
        python -m comps_agent.kb --rebuild-vectors --force   # 全部重算
    """

    import argparse

    parser = argparse.ArgumentParser(description="本地知识库（BM25 + 向量）运维")
    parser.add_argument("--kb-dir", default=str(DEFAULT_KB_DIR))
    parser.add_argument("--status", action="store_true", help="打印知识库与向量索引状态")
    parser.add_argument("--rebuild-vectors", action="store_true", help="重建向量索引")
    parser.add_argument("--force", action="store_true", help="与 --rebuild-vectors 同用：全部重算")
    parser.add_argument("--probe", action="store_true", help="状态检查时真正加载一次模型")
    parser.add_argument("--index", nargs="*", default=None,
                        help="先索引这些文件/目录，再打印状态")
    parser.add_argument("--category", default="", help="配合 --index：入库到哪个分类知识库")
    parser.add_argument("--migrate", action="store_true",
                        help="把老版单库按 project 拆分成分类知识库")
    args = parser.parse_args(argv)

    kb_dir = Path(args.kb_dir).expanduser()
    if args.migrate:
        print(f"迁移完成：{migrate_legacy(kb_dir, log=print)}")
    if args.index:
        target = ensure_project(kb_dir, args.category) if args.category else kb_dir
        outcome = index(args.index, kb_dir=target, log=print)
        print(f"索引完成：{outcome}")
    if args.rebuild_vectors:
        outcome = reindex_all(kb_dir, force=args.force, log=print)
        print(f"重建完成：{outcome['stats']}")
    if args.status or not (args.index or args.rebuild_vectors):
        data = overview(kb_dir)
        vector = data["vector"]
        print(f"知识库：{data['kb_dir']}")
        print(f"  文档 {data['documents']} 个｜chunk {data['chunks']} 块｜类型 {data['by_kind']}")
        for item in data.get("projects") or []:
            print(f"  分类「{item['name']}」：{item['documents']} 个文件 / {item['chunks']} 块")
        print(f"  向量：enabled={vector['enabled']} ready={vector['ready']} "
              f"coverage={vector['coverage']} 已算 {vector['vectors']}/{vector['chunks']} "
              f"（dim={vector['dim']}, model={vector['model']}）")
        if vector["reason"]:
            print(f"  提示：{vector['reason']}")
        if vector["last_error"]:
            print(f"  上次错误：{vector['last_error']}")
    return 0


if __name__ == "__main__":  # pragma: no cover - 手工运维入口
    raise SystemExit(_main())
