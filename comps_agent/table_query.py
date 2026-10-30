"""Schema-aware structured queries for spreadsheet knowledge-base records."""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass


@dataclass(frozen=True)
class ColumnRef:
    source_id: int
    column_id: int
    name: str
    normalized_name: str
    data_type: str


@dataclass(frozen=True)
class QueryFilter:
    column: str
    op: str
    value: object


@dataclass(frozen=True)
class QueryPlan:
    intent: str
    source_ids: tuple[int, ...]
    filters: tuple[QueryFilter, ...]
    select: tuple[str, ...]
    sort: tuple[tuple[str, str], ...]
    limit: int


FIELD_ALIASES = {
    "名称": "项目名称",
    "项目名": "项目名称",
    "企业名称": "项目名称",
    "公司名称": "项目名称",
    "投资日期": "投资时间",
    "投资年份": "投资时间",
    "投出日期": "投资时间",
    "金额": "投资金额（万元）",
    "投资额": "投资金额（万元）",
    "出资金额": "投资金额（万元）",
    "内部收益率": "IRR",
    "所属行业": "行业",
    "退出日期": "退出时间",
}


def _normalize(name: str) -> str:
    return re.sub(r"\s+", "", name or "").casefold()


def available_fields(con: sqlite3.Connection, source_ids: list[int]) -> list[str]:
    if not source_ids:
        return []
    marks = ",".join("?" for _ in source_ids)
    rows = con.execute(
        f"SELECT DISTINCT name FROM table_columns WHERE source_id IN ({marks}) "
        "ORDER BY name",
        source_ids,
    ).fetchall()
    return [str(row[0]) for row in rows]


def resolve_column(con: sqlite3.Connection, name: str,
                   source_ids: list[int]) -> list[ColumnRef]:
    """Resolve a user-facing field name through names and generic aliases."""

    if not source_ids:
        return []
    normalized = _normalize(name)
    target = FIELD_ALIASES.get(name.strip(), name.strip())
    normalized_target = _normalize(target)
    marks = ",".join("?" for _ in source_ids)
    rows = con.execute(
        "SELECT id,source_id,name,normalized_name,data_type "
        f"FROM table_columns WHERE source_id IN ({marks}) "
        "ORDER BY source_id,ordinal",
        source_ids,
    ).fetchall()
    exact = [
        ColumnRef(int(row[1]), int(row[0]), str(row[2]), str(row[3]), str(row[4]))
        for row in rows
        if str(row[3]) in {normalized, normalized_target}
    ]
    if exact:
        return exact
    # A field can be written differently across workbooks. Match alias targets
    # against each stored column's normalized name without using user input as SQL.
    return [
        ColumnRef(int(row[1]), int(row[0]), str(row[2]), str(row[3]), str(row[4]))
        for row in rows
        if _normalize(FIELD_ALIASES.get(str(row[2]), "")) == normalized
    ]


def _first_column(con: sqlite3.Connection, name: str,
                  source_ids: list[int]) -> str:
    refs = resolve_column(con, name, source_ids)
    return refs[0].name if refs else ""


def _intent(question: str) -> str:
    if re.search(r"多少个|几个|数量|总数", question):
        return "count"
    if re.search(r"合计|总额|总计", question):
        return "sum"
    if re.search(r"最大", question):
        return "max"
    if re.search(r"最小", question):
        return "min"
    if re.search(r"平均", question):
        return "avg"
    return "list"


def _value_in_question(con: sqlite3.Connection, column: str,
                       source_ids: list[int], question: str) -> str:
    refs = resolve_column(con, column, source_ids)
    if not refs:
        return ""
    marks = ",".join("?" for _ in refs)
    rows = con.execute(
        f"SELECT DISTINCT text_norm FROM table_values "
        f"WHERE column_id IN ({marks}) AND text_norm <> ''",
        [ref.column_id for ref in refs],
    ).fetchall()
    needle = _normalize(question)
    values = [str(row[0]) for row in rows
              if len(str(row[0])) >= 2 and str(row[0]) in needle]
    return max(values, key=len) if values else ""


def plan_query(con: sqlite3.Connection, question: str,
               source_ids: list[int]) -> QueryPlan | None:
    """Translate deterministic table questions into a validated query plan."""

    if not question.strip() or not source_ids:
        return None
    filters: list[QueryFilter] = []
    year_match = re.search(r"(?<!\d)(20\d{2})\s*年", question)
    if year_match:
        if "退出" in question:
            field = _first_column(con, "退出时间", source_ids)
        elif re.search(r"投资|投了|投过|所投", question):
            field = _first_column(con, "投资时间", source_ids)
        else:
            field = ""
        if field:
            filters.append(QueryFilter(field, "year", year_match.group(1)))

    lookup = re.search(
        r"(项目名称|项目编号|序号|编号)\s*(?:为|是|=|：|:)?\s*"
        r"[\"'“”]?([^\"'“”\s，。；,;|]+?)"
        r"(?=$|[\s，。；,;|]|的)",
        question,
    )
    if lookup:
        field = _first_column(con, lookup.group(1), source_ids)
        value = lookup.group(2).strip()
        if field and value:
            filters.append(QueryFilter(field, "eq", value))

    industry = _value_in_question(con, "行业", source_ids, question)
    if industry:
        field = _first_column(con, "行业", source_ids)
        filters.append(QueryFilter(field, "eq", industry))

    amount_match = re.search(
        r"(?:投资)?(?:金额|投资额).*?(大于等于|小于等于|大于|超过|低于|小于|>=|<=|>|<)\s*"
        r"([+-]?\d[\d,]*(?:\.\d+)?)",
        question,
    )
    if amount_match:
        field = _first_column(con, "投资金额（万元）", source_ids)
        ops = {
            "大于等于": "gte", ">=": "gte", "大于": "gt", "超过": "gt", ">": "gt",
            "小于等于": "lte", "<=": "lte", "低于": "lt", "小于": "lt", "<": "lt",
        }
        if field:
            filters.append(QueryFilter(
                field, ops[amount_match.group(1)],
                float(amount_match.group(2).replace(",", "")),
            ))

    if not filters:
        return None

    select = ["项目名称"]
    for candidate in available_fields(con, source_ids):
        normalized_candidate = _normalize(candidate)
        aliases = [candidate] + [
            alias for alias, target in FIELD_ALIASES.items()
            if _normalize(target) == normalized_candidate
        ]
        if any(_normalize(alias) in _normalize(question) for alias in aliases):
            if candidate not in select:
                select.append(candidate)
    if "金额" in question:
        amount_field = _first_column(con, "投资金额（万元）", source_ids)
        if amount_field and amount_field not in select:
            select.append(amount_field)

    primary = filters[0].column
    return QueryPlan(
        intent=_intent(question),
        source_ids=tuple(source_ids),
        filters=tuple(filters),
        select=tuple(select),
        sort=((primary, "asc"),),
        limit=100,
    )
