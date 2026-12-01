"""Local, read-only data governance for a mixed folder of company documents.

The first useful step before feeding files to an LLM is not "summarise every
document"; it is knowing *what files exist*, *what key facts they contain*, and
*where two files disagree*.  This module implements that narrow slice:

* a file ledger (format, version signal, entity, period, parse quality, hash);
* a normalised fact table (entity / metric / period / unit / value / source);
* cross-file conflict detection with unit normalisation and review state.

Nothing here rewrites a source file.  Suggested values are advisory, and the
only persisted state is a small review log under ``output/gov/``.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import threading
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from . import documents, table_index

ROOT = Path(__file__).resolve().parent.parent
REVIEW_LOCK = threading.Lock()

_UNIT_MULT = {"元": 1.0, "千元": 1.0e3, "万元": 1.0e4, "亿元": 1.0e8, "%": 1.0, "人": 1.0}
_UNIT_ORDER = ("亿元", "千元", "万元", "元", "%", "人")
_CURRENCY_ALIASES = {
    "人民币": "CNY", "RMB": "CNY", "CNY": "CNY",
    "美元": "USD", "美金": "USD", "USD": "USD",
    "港元": "HKD", "港币": "HKD", "HKD": "HKD",
    "欧元": "EUR", "EUR": "EUR",
}

_METRIC_ALIASES: dict[str, tuple[str, ...]] = {
    "营业收入": ("营业收入", "销售收入", "主营业务收入", "营收", "营业额"),
    "营业总收入": ("营业总收入", "总营业收入"),
    "营业成本": ("营业成本", "主营业务成本", "销售成本"),
    "毛利率": ("毛利率", "销售毛利率"),
    "净利润": ("净利润", "净利", "税后利润"),
    "归母净利润": ("归母净利润", "归属于母公司股东的净利润", "归属于母公司所有者的净利润", "归母净利"),
    "利润总额": ("利润总额", "税前利润"),
    "总资产": ("总资产", "资产总计", "资产总额"),
    "总负债": ("总负债", "负债合计", "负债总计"),
    "净资产": ("净资产", "所有者权益合计", "股东权益合计", "净资产合计"),
    "资产负债率": ("资产负债率", "负债率"),
    "经营活动现金流净额": ("经营活动现金流净额", "经营活动产生的现金流量净额", "经营现金流净额"),
    "货币资金": ("货币资金", "现金及现金等价物"),
    "应收账款": ("应收账款", "应收款项"),
    "存货": ("存货",),
    "有息负债": ("有息负债", "有息债务", "带息负债"),
    "研发费用": ("研发费用", "研发支出"),
    "销售费用": ("销售费用",),
    "管理费用": ("管理费用",),
    "员工人数": ("员工人数", "在职员工人数", "职工人数"),
    "注册资本": ("注册资本", "注册资金"),
}

_AMOUNT_METRICS = {
    "营业收入", "营业总收入", "营业成本", "净利润", "归母净利润", "利润总额",
    "总资产", "总负债", "净资产", "经营活动现金流净额", "货币资金", "应收账款",
    "存货", "有息负债", "研发费用", "销售费用", "管理费用", "注册资本",
}
_RATE_METRICS = {"毛利率", "资产负债率"}
_COUNT_METRICS = {"员工人数"}

_CANONICAL_BY_ALIAS: dict[str, str] = {}
for _canonical, _aliases in _METRIC_ALIASES.items():
    for _alias in _aliases:
        _CANONICAL_BY_ALIAS[_alias] = _canonical

_METRIC_PATTERN = re.compile(
    "(" + "|".join(sorted((re.escape(alias) for alias in _CANONICAL_BY_ALIAS),
                           key=len, reverse=True)) + ")"
)
_DERIVED_METRIC_SUFFIXES = (
    "周转率", "周转天数", "占比", "比例", "增长率", "增速", "变动率",
)

_CN_PERIOD = re.compile(
    r"(?<!\d)(20\d{2})\s*(?:年|年度)\s*(?:(\d{1,2})\s*月(?:\s*(\d{1,2})\s*日)?)?"
)
_ISO_PERIOD = re.compile(r"(?<!\d)(20\d{2})[-/.](\d{1,2})(?:[-/.](\d{1,2}))?(?!\d)")
_HALF_YEAR = re.compile(
    r"(?<!\d)(20\d{2})\s*(?:年)?\s*(?:上半年|半年度|中报|半年报|H1)(?!\d)",
    re.I,
)
_SECOND_HALF = re.compile(r"(?<!\d)(20\d{2})\s*(?:年)?\s*(?:下半年|H2)(?!\d)", re.I)
_JAN_JUN = re.compile(r"(?<!\d)(20\d{2})\s*年\s*1\s*[-—~至]\s*6\s*月")
_JUL_DEC = re.compile(r"(?<!\d)(20\d{2})\s*年\s*7\s*[-—~至]\s*12\s*月")
_VALID_PERIOD = re.compile(r"20\d{2}(?:-\d{2}(?:-\d{2})?|H[12])?")

_NUMBER_RE = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)")
_TEXT_AMOUNT = re.compile(
    r"(?<![\d.])(?P<num>[+-]?(?:\d[\d,]*(?:\.\d+)?|\.\d+))"
    r"\s*(?P<unit>亿元|千元|万元|元|%)?"
)
_EQUITY_TRANSFER_CAPITAL = re.compile(
    r"(?P<transferor>[\u4e00-\u9fffA-Za-z0-9（）()·&]{2,40}?)"
    r"\s*同意以人民币\s*(?P<price>\d[\d,]*(?:\.\d+)?)\s*万元"
    r"[^，。；\n]{0,100}?注册资本人民币\s*"
    r"(?P<capital>\d[\d,]*(?:\.\d+)?)\s*万元"
    r"[^，。；\n]{0,30}?转让给"
    r"(?P<transferee>[\u4e00-\u9fffA-Za-z0-9（）()·&]{2,40}?)"
    r"(?=[，。；\n（(]|$)"
)

_COMPANY_SUFFIXES = ("股份有限公司", "有限责任公司", "集团有限公司", "有限公司", "集团")
_GENERIC_ENTITY_WORDS = {"本公司", "贵公司", "该公司", "目标公司", "标的公司", "公司"}

_META_HEADERS = {"行次", "序号", "编号", "附注", "备注", "页次", "币种", "币别", "货币", "单位"}
_LABEL_HEADERS = {"项目", "指标", "科目", "重要科目", "报表项目", "财务指标"}
_ENTITY_HEADERS = {
    "公司", "公司名称", "企业名称", "主体", "主体名称", "被投企业",
    "客户名称", "项目公司", "股东姓名/名称", "股东姓名", "股东名称",
    "合伙人姓名", "合伙人名称", "出资人姓名", "出资人名称",
}


@dataclass
class FileInfo:
    file_id: str
    name: str
    ext: str
    size: int
    modified: str
    sha256: str
    status: str
    status_label: str
    entity: str
    entity_key: str
    period: str
    parse_ok: bool
    parse_note: str
    pages: int
    chars: int
    table_count: int = 0
    fact_count: int = 0
    duplicate_of: str = ""
    authority_rank: int = 0
    path: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "file_id": self.file_id,
            "name": self.name,
            "ext": self.ext,
            "size": self.size,
            "modified": self.modified,
            "sha256": self.sha256,
            "status": self.status,
            "status_label": self.status_label,
            "entity": self.entity,
            "entity_key": self.entity_key,
            "period": self.period,
            "parse_ok": self.parse_ok,
            "parse_note": self.parse_note,
            "pages": self.pages,
            "chars": self.chars,
            "table_count": self.table_count,
            "fact_count": self.fact_count,
            "duplicate_of": self.duplicate_of,
            "authority_rank": self.authority_rank,
            "path": self.path,
        }


@dataclass
class Source:
    name: str
    data: bytes
    path: Path | None = None
    modified: str = ""
    read_error: str = ""


@dataclass
class Fact:
    fact_id: str
    entity: str
    entity_key: str
    metric: str
    metric_key: str
    period: str
    source_label: str
    value: float | None
    value_base: float | None
    unit: str
    currency: str
    display: str
    raw: str
    file_id: str
    file: str
    locator: str
    quote: str
    confidence: float
    file_status: str
    file_status_label: str
    authority_rank: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "fact_id": self.fact_id,
            "entity": self.entity,
            "entity_key": self.entity_key,
            "metric": self.metric,
            "metric_key": self.metric_key,
            "period": self.period,
            "source_label": self.source_label,
            "value": self.value,
            "value_base": self.value_base,
            "unit": self.unit,
            "currency": self.currency,
            "display": self.display,
            "raw": self.raw,
            "file_id": self.file_id,
            "file": self.file,
            "locator": self.locator,
            "quote": self.quote,
            "confidence": self.confidence,
            "file_status": self.file_status,
            "file_status_label": self.file_status_label,
            "authority_rank": self.authority_rank,
        }


# --------------------------------------------------------------------------- #
# Inputs and file ledger
# --------------------------------------------------------------------------- #


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data or b"").hexdigest()


def _short_hash(value: str) -> str:
    return hashlib.sha1(value.encode("utf-8")).hexdigest()[:16]


def _display_size(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.0f} KB"
    return f"{size / 1024 / 1024:.1f} MB"


def _clean_name(name: str) -> str:
    text = str(name or "").replace("\\", "/").strip()
    while text.startswith("./"):
        text = text[2:]
    return text[:500] or "material"


def _is_hidden_path(path: Path) -> bool:
    return any(part.startswith(".") or part == "__MACOSX" for part in path.parts)


def _sources(files: Iterable[Any]) -> list[Source]:
    out: list[Source] = []
    for item in files or []:
        if isinstance(item, (tuple, list)) and len(item) >= 2:
            name, data = str(item[0]), item[1]
            if isinstance(data, bytearray):
                data = bytes(data)
            if isinstance(data, bytes):
                out.append(Source(name=_clean_name(name), data=data))
            continue
        try:
            path = Path(item).expanduser()
        except (TypeError, ValueError):
            continue
        if path.is_dir():
            base = path.parent
            for child in sorted(path.rglob("*")):
                if not child.is_file() or _is_hidden_path(child.relative_to(path)):
                    continue
                if child.name in {"Thumbs.db", "desktop.ini"} or child.name.startswith("~$"):
                    continue
                try:
                    data = child.read_bytes()
                    stat = child.stat()
                except OSError as exc:
                    out.append(Source(
                        name=str(child.relative_to(base)).replace("\\", "/"),
                        data=b"", path=child, read_error=f"无法读取文件：{exc}",
                    ))
                    continue
                out.append(Source(
                    name=str(child.relative_to(base)).replace("\\", "/"),
                    data=data, path=child,
                    modified=datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d"),
                ))
            continue
        if not path.exists():
            out.append(Source(name=path.name, data=b"", path=path,
                              read_error="文件不存在"))
            continue
        try:
            data = path.read_bytes()
            stat = path.stat()
        except OSError as exc:
            out.append(Source(name=path.name, data=b"", path=path,
                              read_error=f"无法读取文件：{exc}"))
            continue
        out.append(Source(
            name=_clean_name(path.name), data=data, path=path,
            modified=datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d"),
        ))
    return out


def _status_from_name(name: str) -> tuple[str, str, int]:
    text = name.casefold()
    if re.search(r"终稿|定稿|终版|正式|盖章|签章|签字|已审批|已批准|审计报告|最终版", text):
        rank = 60
        if re.search(r"审计|盖章|签章|签字", text):
            rank += 5
        return "final", "终稿/正式", rank
    if re.search(r"草稿|初稿|讨论稿|待审|未定稿|draft|wip", text):
        return "draft", "草稿", 10
    if re.search(r"旧版|历史版本|历史稿|作废|过期|backup|备份|obsolete", text):
        return "old", "旧版/作废", 0
    return "unknown", "未标注", 30


def _clean_entity(name: str) -> str:
    text = re.sub(r"[\s（）()·,，:：;；]+", "", name or "")
    for prefix in ("本公司", "贵公司", "该公司", "目标公司", "标的公司"):
        if text.startswith(prefix) and len(text) > len(prefix):
            text = text[len(prefix):]
    return text.strip("-_—")


def _entity_from_name(name: str) -> str:
    stem = Path(name).stem
    candidates: list[str] = []
    for suffix in _COMPANY_SUFFIXES:
        for match in re.finditer(re.escape(suffix), stem):
            start = max(0, match.start() - 32)
            prefix = stem[start:match.start()]
            prefix = re.split(r"[。；;，,、\s|/\\()（）:：\[\]【】]", prefix)[-1]
            prefix = re.sub(r"^(?:本|贵|该|目标|标的|被投|收购方|转让方)?", "", prefix)
            candidate = _clean_entity(prefix + suffix)
            if len(prefix) >= 2 and candidate not in _GENERIC_ENTITY_WORDS:
                candidates.append(candidate)
    if candidates:
        return max(candidates, key=lambda value: (len(value), value))
    return ""


def _entity_from_text(text: str) -> str:
    window = text[:12000]
    candidates: list[str] = []
    for suffix in ("股份有限公司", "有限责任公司", "有限公司", "集团"):
        for match in re.finditer(re.escape(suffix), window):
            start = max(0, match.start() - 28)
            prefix = window[start:match.start()]
            prefix = re.split(r"[。；;，,、\s|/\\()（）:：\[\]【】\n\r]", prefix)[-1]
            prefix = re.sub(
                r"^(?:本|贵|该|目标|标的|被投|收购方|转让方|由|与|及|和|对|在|是|为|经|根据|关于)+",
                "", prefix,
            )
            candidate = _clean_entity(prefix + suffix)
            if 2 <= len(prefix) <= 24 and candidate not in _GENERIC_ENTITY_WORDS:
                candidates.append(candidate)
    if not candidates:
        return ""
    counts = Counter(candidates)
    return max(counts, key=lambda value: (counts[value], len(value), value))


def _entity_key(entity: str) -> str:
    text = _clean_entity(entity)
    if not text:
        return "未识别主体"
    text = re.sub(r"(?:股份有限公司|有限责任公司|有限公司|集团有限公司|集团|公司)+$", "", text)
    return text or "未识别主体"


def _period_from_text(text: str) -> str:
    value = text or ""
    candidates: list[tuple[int, str]] = []
    for match in _JAN_JUN.finditer(value):
        candidates.append((5, f"{match.group(1)}H1"))
    for match in _JUL_DEC.finditer(value):
        candidates.append((5, f"{match.group(1)}H2"))
    for match in _HALF_YEAR.finditer(value):
        candidates.append((5, f"{match.group(1)}H1"))
    for match in _SECOND_HALF.finditer(value):
        candidates.append((5, f"{match.group(1)}H2"))
    for match in _CN_PERIOD.finditer(value):
        year, month, day = match.groups()
        if month:
            period = f"{year}-{int(month):02d}"
            if day:
                period += f"-{int(day):02d}"
            candidates.append((3 if day else 2, period))
        else:
            candidates.append((1, year))
    for match in _ISO_PERIOD.finditer(value):
        year, month, day = match.groups()
        period = f"{year}-{int(month):02d}"
        if day:
            period += f"-{int(day):02d}"
        candidates.append((3 if day else 2, period))
    if not candidates:
        return ""
    return max(candidates, key=lambda item: (
        item[0], item[1].count("-"), len(item[1]), item[1]))[1]


def _normal_period(period: str) -> str:
    value = (period or "").strip().replace("年", "-").replace("月", "")
    value = value.strip("-/")
    match = _VALID_PERIOD.search(value)
    return match.group(0) if match else ""


# --------------------------------------------------------------------------- #
# Units, currencies and amount normalisation
# --------------------------------------------------------------------------- #


def _unit_from_text(text: str) -> str:
    value = str(text or "").replace(" ", "")
    for unit in _UNIT_ORDER:
        if unit == "%":
            if "%" in value or "百分比" in value:
                return "%"
        elif unit == "人":
            if "员工" in value and "人" in value:
                return "人"
        elif unit in value:
            return unit
    return ""


def _unit_from_document(text: str) -> str:
    """Pick up a unit stated once in a heading/note, e.g. 「单位：万元」."""

    head = (text or "")[:6000]
    match = re.search(
        r"(?:金额单位|货币单位|单位)\s*[:：]?\s*(?:人民币)?\s*(亿元|千元|万元|元)",
        head,
    )
    if match:
        return match.group(1)
    match = re.search(r"[（(]\s*(?:单位\s*[:：]?\s*)?(亿元|千元|万元|元)\s*[)）]", head)
    return match.group(1) if match else ""


def _currency_from_text(text: str) -> str:
    value = str(text or "")
    for alias, code in _CURRENCY_ALIASES.items():
        if alias in value:
            return code
    return "CNY"


def _number(raw: str) -> float | None:
    text = str(raw or "").strip().replace(",", "").replace("，", "")
    negative = text.startswith("(") and text.endswith(")")
    if negative:
        text = text[1:-1]
    text = text.replace("%", "").replace("元", "").strip()
    match = _NUMBER_RE.search(text)
    if not match:
        return None
    try:
        value = float(match.group(0))
    except ValueError:
        return None
    if not math.isfinite(value):
        return None
    return -value if negative else value


def _normalise_value(value: float | None, unit: str) -> float | None:
    if value is None:
        return None
    if unit in _UNIT_MULT:
        return value * _UNIT_MULT[unit]
    return value


def _display_value(raw: str, unit: str) -> str:
    text = str(raw or "").strip()
    if unit and unit not in text:
        text += unit
    return text


def _metric_default_unit(metric: str) -> str:
    if metric in _RATE_METRICS:
        return "%"
    if metric in _COUNT_METRICS:
        return "人"
    return ""


def _canonical_metric(label: str) -> tuple[str, str, str]:
    raw_label = re.sub(r"\s+", "", str(label or "").strip())
    cleaned = re.sub(r"^[一二三四五六七八九十百0-9]+[、.．)）]", "", raw_label)
    cleaned = re.sub(r"^[（(][一二三四五六七八九十百0-9]+[)）]", "", cleaned)
    cleaned = re.sub(r"^(?:其中|加|减|调整后)\s*[:：]?", "", cleaned)
    cleaned = cleaned.strip("：:;；。")
    base = re.sub(r"[（(][^)）]*(?:元|%|人|币|美元|港元)[^)）]*[)）]", "", cleaned)
    base = base.strip("：:;；。")
    canonical = _CANONICAL_BY_ALIAS.get(base) or _CANONICAL_BY_ALIAS.get(cleaned)
    if canonical:
        return canonical, canonical, cleaned
    return cleaned, f"g:{cleaned.casefold()}", cleaned


def _base_header(name: str) -> str:
    return re.sub(r"_\d+$", "", str(name or "").strip())


def _is_label_header(name: str) -> bool:
    return _base_header(name) in _LABEL_HEADERS


def _is_meta_header(name: str) -> bool:
    return _base_header(name) in _META_HEADERS


def _period_from_header(name: str, fallback: str) -> str:
    base = _base_header(name)
    if "期初" in base or "年初" in base:
        return "期初"
    if "上年" in base or "上期" in base:
        return "上年"
    period = _period_from_text(base)
    return period or fallback


# --------------------------------------------------------------------------- #
# Fact extraction
# --------------------------------------------------------------------------- #


def _record_unit(record: table_index.TableRecord, headers: list[str]) -> tuple[str, str]:
    for header in headers:
        base = _base_header(header)
        value = record.display.get(header) or ""
        if base in {"单位", "金额单位"}:
            return _unit_from_text(value), _currency_from_text(value)
        if base in {"币种", "币别", "货币"}:
            return _unit_from_text(value), _currency_from_text(value)
    return "", "CNY"


def _make_fact(info: FileInfo, *, entity: str, metric: str, metric_key: str,
               period: str, source_label: str, value: float | None,
               unit: str, currency: str, raw: str, locator: str, quote: str,
               confidence: float) -> Fact | None:
    if value is None or not math.isfinite(value):
        return None
    metric_unit = unit or _metric_default_unit(metric)
    normalized = _normalise_value(value, metric_unit)
    display = _display_value(raw, metric_unit)
    fact_id = _short_hash("|".join([
        info.file_id, _entity_key(entity), metric_key, period, metric_unit,
        f"{normalized:.8f}" if normalized is not None else raw, locator,
    ]))
    return Fact(
        fact_id=fact_id,
        entity=entity or "未识别主体",
        entity_key=_entity_key(entity),
        metric=metric,
        metric_key=metric_key,
        period=period,
        source_label=source_label,
        value=value,
        value_base=normalized,
        unit=metric_unit,
        currency=currency or "CNY",
        display=display,
        raw=raw,
        file_id=info.file_id,
        file=info.name,
        locator=locator,
        quote=quote,
        confidence=round(confidence, 2),
        file_status=info.status,
        file_status_label=info.status_label,
        authority_rank=info.authority_rank,
    )


def _facts_from_tables(info: FileInfo, tables: list[table_index.StructuredTable],
                       default_period: str, include_generic: bool,
                       unit_hint: str, currency_hint: str) -> list[Fact]:
    facts: list[Fact] = []
    for table in tables:
        headers = [column.name for column in table.columns]
        table_period = _normal_period(table.period) or default_period
        label_indexes = [index for index, header in enumerate(headers)
                         if _is_label_header(header)]
        metric_indexes = [index for index, header in enumerate(headers)
                          if _canonical_metric(header)[1] in _CANONICAL_BY_ALIAS.values()]
        entity_header = next((header for header in headers
                              if _base_header(header) in _ENTITY_HEADERS), "")

        if metric_indexes and not label_indexes:
            for record in table.records:
                if any(
                    (record.display.get(header) or "").strip() in {"合计", "总计"}
                    for header in headers
                ):
                    continue
                row_entity = (record.display.get(entity_header) or info.entity) if entity_header else info.entity
                for index in metric_indexes:
                    header = headers[index]
                    normalized = record.values.get(header)
                    if normalized is None or normalized.data_type not in {"number", "percent"}:
                        continue
                    metric, metric_key, source_label = _canonical_metric(header)
                    if entity_header and metric == "注册资本":
                        metric = metric_key = "股东出资额"
                    if metric in _AMOUNT_METRICS and normalized.data_type == "percent":
                        continue
                    unit = _unit_from_text(header) or unit_hint or _metric_default_unit(metric)
                    currency = _currency_from_text(header) or currency_hint
                    raw = record.display.get(header) or normalized.display
                    value = _number(raw)
                    if value is None:
                        value = normalized.number
                    fact = _make_fact(
                        info, entity=row_entity, metric=metric, metric_key=metric_key,
                        period=table_period, source_label=source_label, value=value,
                        unit=unit, currency=currency, raw=raw,
                        locator=f"第{record.row_number}行 · {table.sheet_name or '表格'}",
                        quote=f"{source_label}: {raw}", confidence=0.88,
                    )
                    if fact:
                        facts.append(fact)
            continue

        for position, label_index in enumerate(label_indexes):
            group_end = label_indexes[position + 1] if position + 1 < len(label_indexes) else len(headers)
            value_indexes = [index for index in range(label_index + 1, group_end)
                             if not _is_meta_header(headers[index])]
            if not value_indexes:
                continue
            for record in table.records:
                label = record.display.get(headers[label_index]) or ""
                label = re.sub(r"\s+", "", label)
                if not label or _NUMBER_RE.fullmatch(label):
                    continue
                metric, metric_key, source_label = _canonical_metric(label)
                is_canonical = metric_key in _CANONICAL_BY_ALIAS.values()
                statement_table = table.report_type in {"资产负债表", "利润表", "现金流量表"}
                if not is_canonical and not (include_generic or statement_table):
                    continue
                record_unit, record_currency = _record_unit(record, headers)
                label_unit = _unit_from_text(label)
                row_entity = (record.display.get(entity_header) or info.entity) if entity_header else info.entity
                for index in value_indexes:
                    header = headers[index]
                    normalized = record.values.get(header)
                    if normalized is None or normalized.data_type not in {"number", "percent"}:
                        continue
                    raw = record.display.get(header) or normalized.display
                    value = _number(raw)
                    if value is None:
                        value = normalized.number
                    if value is None:
                        continue
                    unit = (record_unit or _unit_from_text(header) or label_unit
                            or unit_hint or _metric_default_unit(metric))
                    if normalized.data_type == "percent" and unit == "%" and value <= 1.0 and "%" not in raw:
                        value *= 100
                    currency = record_currency or _currency_from_text(header) or currency_hint
                    period = _period_from_header(header, table_period)
                    confidence = 0.94 if _VALID_PERIOD.fullmatch(period) and unit else 0.78
                    fact = _make_fact(
                        info, entity=row_entity, metric=metric, metric_key=metric_key,
                        period=period, source_label=source_label, value=value,
                        unit=unit, currency=currency, raw=raw,
                        locator=f"第{record.row_number}行 · {table.sheet_name or '表格'}",
                        quote=f"{source_label}: {raw}{(' ' + unit) if unit else ''}",
                        confidence=confidence,
                    )
                    if fact:
                        facts.append(fact)
    return facts


def _amount_tokens(text: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for match in _TEXT_AMOUNT.finditer(text):
        value = _number(match.group("num"))
        if value is None:
            continue
        unit = match.group("unit") or ""
        start, end = match.span()
        after = text[end:end + 1]
        if not unit and after in {"年", "月", "日", "季"}:
            continue
        if not unit and re.match(r"[-/.]\d", text[end:end + 2]):
            continue
        if not unit and 1900 <= abs(value) <= 2099:
            continue
        before = text[max(0, start - 1):start]
        if not unit and before in {"-", "/", "."}:
            continue
        out.append({"value": value, "unit": unit, "start": start, "end": end})
    return out


def _facts_from_text(info: FileInfo, text: str, default_period: str,
                     unit_hint: str) -> list[Fact]:
    facts: list[Fact] = []
    for line_number, raw_line in enumerate((text or "").splitlines(), start=1):
        line = re.sub(r"[ \t\u3000]+", " ", raw_line).strip()
        if len(line) < 3:
            continue
        for sentence in re.split(r"[。；;]", line):
            if len(sentence) < 4:
                continue
            metric_hits = list(_METRIC_PATTERN.finditer(sentence))
            if not metric_hits:
                continue
            tokens = _amount_tokens(sentence)
            if not tokens:
                continue
            period = _period_from_text(sentence) or default_period
            facts.extend(_transaction_capital_facts(
                info, sentence, line_number, period))
            if not period:
                continue
            used: set[int] = set()
            for hit in metric_hits:
                if hit.group(1) == "注册资本" and "股权转让" in sentence:
                    continue
                if sentence[hit.end():].startswith(_DERIVED_METRIC_SUFFIXES):
                    continue
                metric_alias = hit.group(1)
                metric = _CANONICAL_BY_ALIAS[metric_alias]
                best_index = -1
                best_score = 10**9
                for index, token in enumerate(tokens):
                    if index in used:
                        continue
                    if token["start"] >= hit.end():
                        distance = token["start"] - hit.end()
                    elif token["end"] <= hit.start():
                        distance = hit.start() - token["end"] + 4
                    else:
                        continue
                    if distance > 45:
                        continue
                    if distance < best_score:
                        best_index, best_score = index, distance
                if best_index < 0:
                    continue
                token = tokens[best_index]
                left = min(hit.end(), token["start"])
                right = max(hit.end(), token["start"])
                between = sentence[left:right]
                if re.search(r"同比|环比|增长|下降|增加|减少|上升|下滑|较上|变动", between):
                    continue
                unit = token["unit"] or unit_hint or _metric_default_unit(metric)
                if metric in _AMOUNT_METRICS and unit == "%":
                    continue
                if metric in _RATE_METRICS and unit and unit != "%":
                    continue
                currency = _currency_from_text(sentence[max(0, hit.start() - 12):token["end"] + 12])
                raw = sentence[token["start"]:token["end"]]
                fact = _make_fact(
                    info, entity=info.entity, metric=metric, metric_key=metric,
                    period=period, source_label=metric_alias, value=token["value"],
                    unit=unit, currency=currency, raw=raw,
                    locator=f"第{line_number}行", quote=sentence.strip()[:280],
                    confidence=0.68 if not token["unit"] else 0.76,
                )
                if fact:
                    facts.append(fact)
                    used.add(best_index)
    return facts


def _transaction_capital_facts(
    info: FileInfo,
    sentence: str,
    line_number: int,
    period: str,
) -> list[Fact]:
    """Keep transfer capital amounts as transaction facts, not company aggregates."""

    if "股权转让" not in sentence or "注册资本" not in sentence:
        return []
    out: list[Fact] = []
    for match in _EQUITY_TRANSFER_CAPITAL.finditer(sentence):
        capital = _number(match.group("capital"))
        if capital is None:
            continue
        transferor = match.group("transferor").strip()
        transferee = match.group("transferee").strip()
        entity = f"{transferor} → {transferee}"
        fact = _make_fact(
            info,
            entity=entity,
            metric="股权转让对应注册资本",
            metric_key="equity_transfer_registered_capital",
            period=period,
            source_label="注册资本",
            value=capital,
            unit="万元",
            currency="CNY",
            raw=f"{match.group('capital')}万元",
            locator=f"第{line_number}行",
            quote=match.group(0),
            confidence=0.84,
        )
        if fact:
            out.append(fact)
    return out


def _dedupe_facts(facts: list[Fact]) -> list[Fact]:
    best: dict[tuple, Fact] = {}
    for fact in facts:
        base = round(fact.value_base, 6) if fact.value_base is not None else None
        key = (fact.file_id, fact.entity_key, fact.metric_key, fact.period,
               fact.unit, base, fact.currency)
        prior = best.get(key)
        if prior is None or fact.confidence > prior.confidence:
            best[key] = fact
    return sorted(best.values(), key=lambda item: (
        item.file, item.entity_key, item.metric, item.period, item.value_base or 0,
    ))


# --------------------------------------------------------------------------- #
# Conflict detection and review
# --------------------------------------------------------------------------- #


def _same_value(left: Fact, right: Fact, tolerance: float) -> bool:
    if left.unit == "未标注" or right.unit == "未标注":
        return left.value is not None and right.value is not None and math.isclose(
            left.value, right.value, rel_tol=tolerance, abs_tol=1e-9)
    if left.unit == "%" and right.unit != "%":
        return False
    if right.unit == "%" and left.unit != "%":
        return False
    if left.currency != right.currency:
        return False
    a = left.value_base if left.value_base is not None else left.value
    b = right.value_base if right.value_base is not None else right.value
    if a is None or b is None:
        return False
    return math.isclose(a, b, rel_tol=tolerance, abs_tol=max(1e-9, abs(a) * 1e-12))


def _human_amount(base: float, unit: str) -> str:
    if unit == "%":
        return f"{base:,.2f}%"
    if unit == "人":
        return f"{base:,.0f}人"
    mult = _UNIT_MULT.get(unit)
    if mult:
        value = base / mult
        return f"{value:,.2f}{unit}"
    if base >= 1e8:
        return f"{base / 1e8:,.2f}亿元"
    if base >= 1e4:
        return f"{base / 1e4:,.2f}万元"
    return f"{base:,.2f}元"


def _difference(left: Fact, right: Fact) -> tuple[float, str]:
    a = left.value_base if left.value_base is not None else left.value
    b = right.value_base if right.value_base is not None else right.value
    if a is None or b is None:
        return 0.0, "无法计算"
    denominator = max(abs(a), abs(b))
    rel = abs(a - b) / denominator if denominator else (0.0 if a == b else 1.0)
    percent = rel * 100
    if left.unit == "%" and right.unit == "%":
        detail = f"{abs(a - b):,.2f}个百分点"
    elif left.unit == "人" and right.unit == "人":
        detail = f"{abs(a - b):,.0f}人"
    elif left.unit not in {"未标注", ""} and left.unit == right.unit:
        detail = _human_amount(abs(a - b), left.unit)
    elif left.unit not in {"未标注", ""} and right.unit not in {"未标注", ""}:
        detail = _human_amount(abs(a - b), "元")
    else:
        detail = f"{abs(a - b):,.2f}"
    return round(percent, 2), f"{detail}（{percent:.1f}%）"


def _preference_key(fact: Fact):
    return (-fact.authority_rank, -fact.confidence, fact.file, fact.fact_id)


def _classify(left: Fact, right: Fact, rel_pct: float) -> tuple[str, str, str]:
    if left.file_id == right.file_id:
        return ("internal_conflict", "同文件多值",
                "同一份文件里出现两个不同值，通常是表内合计/分项、重复行或录入错误；应先修源文件。")
    if left.currency != right.currency:
        return ("currency_conflict", "币种不同",
                f"两处分别为 {left.currency} 与 {right.currency}，需要先换算或确认计价币种，不能直接比较。")
    if (left.unit == "%") != (right.unit == "%"):
        return ("unit_conflict", "百分比/金额口径不同",
                "一处是比例，一处是金额或绝对数，属于统计口径不同，不应直接覆盖。")
    if left.unit == "未标注" or right.unit == "未标注":
        return ("unit_unverified", "单位未标注",
                "至少一方没有明确单位，无法判断是数值差异还是万元/元等记录的差异；先补单位。")
    a = abs(left.value_base or 0)
    b = abs(right.value_base or 0)
    if a and b:
        ratio = max(a, b) / min(a, b)
        if any(abs(ratio - scale) / scale < 0.01 for scale in (10, 100, 1000, 10000)):
            return ("scale_error", "疑似数量级错误",
                    f"两者相差约 {ratio:,.0f} 倍，常见于万元/元、百分比/小数或漏写零；先核对单位。")
    if {left.file_status, right.file_status} & {"draft", "old"} and left.file_status != right.file_status:
        return ("version_conflict", "版本冲突",
                "两份文件的版本标记不同（终稿/草稿/旧版），更像是版本先后问题，而不是两个独立口径。")
    if left.source_label != right.source_label:
        return ("definition_conflict", "名称/口径待确认",
                f"指标写法不同（{left.source_label} vs {right.source_label}），可能统计范围不同；先确认是否同一口径。")
    severity = "高" if rel_pct >= 5 else "中"
    return ("true_conflict", f"真冲突（{severity}）",
            "主体、指标、期间一致，但数值不同，且没有发现单位或版本线索；需要回查原始凭证。")


def _suggestion(kind: str, preferred: Fact, other: Fact) -> str:
    if kind == "internal_conflict":
        return "不要自动选值；先修正源文件里的重复行/合计行，再重新核对。"
    if kind == "currency_conflict":
        return "先统一计价币种和汇率来源；换算前不建议采用任一值。"
    if kind == "unit_conflict":
        return "先确认指标口径（比例还是金额）；确认前不直接覆盖。"
    if kind == "unit_unverified":
        return "先补齐单位；补齐前不自动判定谁对。"
    if kind == "scale_error":
        return "优先核对单位与小数点；若确认是录入错误，再按原始凭证修正。"
    if kind == "definition_conflict":
        return "先确认两个指标定义是否一致；确认后再决定采用哪一份。"
    return (f"建议暂以「{preferred.file}」的 {preferred.display} 为准，"
            f"并回查「{other.file}」的原始凭证/计算底稿；差异关闭前不要回写系统。")


def _reviews_path() -> Path:
    override = os.environ.get("COMPS_GOV_REVIEWS")
    return Path(override).expanduser() if override else ROOT / "output" / "gov" / "reviews.json"


def _load_reviews() -> dict[str, dict]:
    path = _reviews_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    reviews = data.get("reviews") if isinstance(data, dict) else {}
    return reviews if isinstance(reviews, dict) else {}


def _write_reviews(reviews: dict[str, dict]) -> None:
    path = _reviews_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps({"version": 1, "reviews": reviews}, ensure_ascii=False,
                               indent=2), encoding="utf-8")
    temp.replace(path)


def save_review(conflict_id: str, action: str, chosen: str = "", note: str = "") -> dict:
    """Record a human decision without touching any source file."""

    if not re.fullmatch(r"[0-9a-f]{8,64}", str(conflict_id or "")):
        return {"error": "无效的差异编号"}
    action = str(action or "").strip()
    if action not in {"confirmed", "ignored", "reset"}:
        return {"error": "无效的操作"}
    chosen = str(chosen or "").strip().lower()
    if chosen not in {"", "a", "b"}:
        return {"error": "无效的采用项"}
    if action == "confirmed" and not chosen:
        return {"error": "确认时请选择采用 A 或 B"}
    note = re.sub(r"\s+", " ", str(note or "")).strip()[:500]
    with REVIEW_LOCK:
        reviews = _load_reviews()
        if action == "reset":
            reviews.pop(conflict_id, None)
        else:
            reviews[conflict_id] = {
                "action": action,
                "chosen": chosen,
                "note": note,
                "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }
        _write_reviews(reviews)
    return {"ok": True, "conflict_id": conflict_id,
            "review": reviews.get(conflict_id, {})}


def _fact_brief(fact: Fact) -> dict[str, Any]:
    return {
        "fact_id": fact.fact_id,
        "file": fact.file,
        "file_id": fact.file_id,
        "value": fact.value,
        "value_base": fact.value_base,
        "unit": fact.unit,
        "currency": fact.currency,
        "display": fact.display,
        "status": fact.file_status,
        "status_label": fact.file_status_label,
        "locator": fact.locator,
        "quote": fact.quote,
        "confidence": fact.confidence,
    }


def _conflicts(facts: list[Fact], tolerance_pct: float,
               reviews: dict[str, dict]) -> list[dict[str, Any]]:
    tolerance = max(0.0, float(tolerance_pct)) / 100.0
    groups: dict[tuple, list[Fact]] = defaultdict(list)
    for fact in facts:
        period = _normal_period(fact.period)
        if not period:
            continue
        groups[(fact.entity_key, fact.metric_key, period)].append(fact)

    conflicts: list[dict[str, Any]] = []
    for (entity_key, metric_key, period), items in groups.items():
        reps: list[list[Fact]] = []
        for fact in sorted(items, key=_preference_key):
            for cluster in reps:
                if _same_value(cluster[0], fact, tolerance):
                    cluster.append(fact)
                    break
            else:
                reps.append([fact])
        if len(reps) < 2:
            continue
        for i in range(len(reps)):
            for j in range(i + 1, len(reps)):
                left = sorted(reps[i], key=_preference_key)[0]
                right = sorted(reps[j], key=_preference_key)[0]
                if left.file_id == right.file_id:
                    continue
                if _same_value(left, right, tolerance):
                    continue
                ordered = sorted([left, right], key=_preference_key)
                preferred, other = ordered[0], ordered[1]
                rel_pct, diff_text = _difference(preferred, other)
                kind, type_label, reason = _classify(preferred, other, rel_pct)
                suggestion = _suggestion(kind, preferred, other)
                severity = "高" if kind in {"internal_conflict", "currency_conflict"} else (
                    "高" if rel_pct >= 10 else ("中" if rel_pct >= 1 else "低"))
                conflict_id = _short_hash("|".join(sorted([
                    preferred.fact_id, other.fact_id, entity_key, metric_key, period,
                ])))
                review = reviews.get(conflict_id, {})
                review_status = {"confirmed": "已确认", "ignored": "已忽略"}.get(
                    review.get("action", ""), "待确认")
                chosen = review.get("chosen", "")
                conflicts.append({
                    "id": conflict_id,
                    "entity": preferred.entity,
                    "entity_key": entity_key,
                    "metric": preferred.metric,
                    "metric_key": metric_key,
                    "period": period,
                    "a": _fact_brief(preferred),
                    "b": _fact_brief(other),
                    "preferred": "a",
                    "suggested_fact_id": preferred.fact_id,
                    "suggested_value": preferred.display,
                    "difference_pct": rel_pct,
                    "difference": diff_text,
                    "type": kind,
                    "type_label": type_label,
                    "severity": severity,
                    "reason": reason,
                    "suggestion": suggestion,
                    "review_status": review_status,
                    "review_action": review.get("action", ""),
                    "review_chosen": chosen,
                    "review_note": review.get("note", ""),
                    "reviewed_at": review.get("ts", ""),
                })
    conflicts.sort(key=lambda item: (
        {"高": 0, "中": 1, "低": 2}.get(item["severity"], 3),
        item["entity_key"], item["metric"], item["period"], item["id"],
    ))
    return conflicts


# --------------------------------------------------------------------------- #
# Public scan
# --------------------------------------------------------------------------- #


def scan(files: Iterable[Any], options: dict | None = None) -> dict[str, Any]:
    """Scan files (``(name, bytes)`` pairs or paths) into ledger/facts/conflicts."""

    opts = dict(options or {})
    default_period = _normal_period(str(opts.get("default_period") or ""))
    include_generic = bool(opts.get("include_generic", False))
    try:
        tolerance_pct = float(opts.get("tolerance_pct", 0.1))
    except (TypeError, ValueError):
        tolerance_pct = 0.1
    tolerance_pct = min(max(tolerance_pct, 0.0), 100.0)

    sources = _sources(files)
    infos: list[FileInfo] = []
    all_facts: list[Fact] = []
    by_hash: dict[str, str] = {}

    for source in sources:
        if source.read_error:
            digest = _sha256(source.data)
            status, status_label, rank = _status_from_name(source.name)
            info = FileInfo(
                file_id=_short_hash(source.name + "|" + digest),
                name=source.name, ext=Path(source.name).suffix.lower().lstrip("."),
                size=len(source.data), modified=source.modified, sha256=digest,
                status=status, status_label=status_label,
                entity=_entity_from_name(source.name) or "未识别主体",
                entity_key=_entity_key(_entity_from_name(source.name)),
                period=default_period or _period_from_text(source.name),
                parse_ok=False, parse_note=source.read_error, pages=0, chars=0,
                authority_rank=rank, path=str(source.path or ""),
            )
            infos.append(info)
            continue

        path = Path(source.name)
        doc = documents.read_document(path, source.data)
        try:
            tables = table_index.extract_tables(path, source.data)
        except Exception as exc:  # noqa: BLE001 - one bad table must not stop the scan
            tables = []
            table_note = f"结构化表抽取失败：{type(exc).__name__}: {exc}"
        else:
            table_note = ""

        status, status_label, rank = _status_from_name(source.name)
        digest = _sha256(source.data)
        entity = _entity_from_name(source.name)
        if not entity and doc.ok:
            entity = _entity_from_text(doc.text)
        entity = entity or "未识别主体"
        period = default_period or _period_from_text(source.name)
        parse_ok = bool(doc.ok or tables)
        parse_note = "; ".join(filter(None, [doc.note, table_note]))
        if not parse_ok and not parse_note:
            parse_note = "未识别到可读文本或结构化表"
        info = FileInfo(
            file_id=_short_hash(source.name + "|" + digest),
            name=source.name, ext=path.suffix.lower().lstrip("."),
            size=len(source.data), modified=source.modified, sha256=digest,
            status=status, status_label=status_label, entity=entity,
            entity_key=_entity_key(entity), period=period,
            parse_ok=parse_ok, parse_note=parse_note, pages=doc.pages,
            chars=doc.chars, table_count=len(tables), authority_rank=rank,
            path=str(source.path or ""),
        )
        if digest in by_hash:
            info.duplicate_of = by_hash[digest]
        else:
            by_hash[digest] = source.name
        infos.append(info)

        unit_hint = _unit_from_text(source.name) or (
            _unit_from_document(doc.text) if doc.ok else "")
        currency_hint = _currency_from_text(source.name)
        facts = _facts_from_tables(info, tables, period, include_generic,
                                   unit_hint, currency_hint)
        suffix = path.suffix.lower()
        flattened_table_text = bool(tables) and suffix in {".pptx", ".pptm", ".potx"}
        if doc.ok and doc.text and not flattened_table_text and suffix not in {
            ".xlsx", ".xlsm", ".xltx", ".xls", ".csv", ".tsv",
        }:
            facts.extend(_facts_from_text(info, doc.text, period, unit_hint))
        facts = _dedupe_facts(facts)
        info.fact_count = len(facts)
        all_facts.extend(facts)

    all_facts = _dedupe_facts(all_facts)
    for info in infos:
        info.fact_count = sum(1 for fact in all_facts if fact.file_id == info.file_id)
    reviews = _load_reviews()
    conflicts = _conflicts(all_facts, tolerance_pct, reviews)

    status_counts = Counter(info.status_label for info in infos)
    format_counts = Counter((info.ext or "无扩展名").upper() for info in infos)
    type_counts = Counter(item["type_label"] for item in conflicts)
    parse_failed = [info.name for info in infos if not info.parse_ok]
    missing_units = sum(1 for fact in all_facts if fact.unit == "未标注")
    unknown_entities = sum(1 for info in infos if info.entity_key == "未识别主体")
    pending = sum(1 for item in conflicts if item["review_status"] == "待确认")

    notes = [
        "本流程只读取源文件；确认/忽略只写入 output/gov/reviews.json，不会修改原始文件。",
        "金额按文件中的单位统一换算为元后再比对；比例保留百分比。",
        "只比较主体、指标、期间完全一致的事实；未标期间、期初/上年等期间不会自动配对。",
        "跨文件差异只比较不同文件；同一文件内的重复值不自动判为冲突。",
        "建议采用值只是排序建议，最终需要人工确认。",
    ]
    if parse_failed:
        notes.append(f"{len(parse_failed)} 个文件解析失败或没有可读文本，已在台账中标出。")
    if missing_units:
        notes.append(f"{missing_units} 条事实没有识别到单位，相关差异会被标为“单位未标注”。")
    if unknown_entities:
        notes.append(f"{unknown_entities} 个文件没有识别出主体名称，可能被归入“未识别主体”一起比对。")

    summary = {
        "files": len(infos),
        "parsed": sum(1 for info in infos if info.parse_ok),
        "parse_failed": len(parse_failed),
        "duplicates": sum(1 for info in infos if info.duplicate_of),
        "facts": len(all_facts),
        "conflicts": len(conflicts),
        "pending": pending,
        "confirmed": sum(1 for item in conflicts if item["review_status"] == "已确认"),
        "ignored": sum(1 for item in conflicts if item["review_status"] == "已忽略"),
        "missing_units": missing_units,
        "unknown_entities": unknown_entities,
        "status_counts": dict(status_counts),
        "formats": dict(format_counts),
        "conflict_types": dict(type_counts),
    }
    return {
        "ok": True,
        "options": {
            "tolerance_pct": tolerance_pct,
            "default_period": default_period,
            "include_generic": include_generic,
        },
        "summary": summary,
        "ledger": [info.to_dict() | {"size_label": _display_size(info.size)} for info in infos],
        "facts": [fact.to_dict() for fact in all_facts],
        "conflicts": conflicts,
        "notes": notes,
    }
