"""Schema-aware structured queries for spreadsheet knowledge-base records."""

from __future__ import annotations

import re
import json
import os
import sqlite3
from dataclasses import dataclass

from . import llm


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


@dataclass(frozen=True)
class StructuredResult:
    intent: str
    count: int
    rows: tuple[dict, ...]
    plan: QueryPlan
    truncated: bool
    record_keys: tuple[tuple[str, str, str], ...] = ()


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
    "收益": "收益情况(万元）",
}


def _normalize(name: str) -> str:
    return re.sub(r"\s+", "", name or "").casefold()


def available_fields(con: sqlite3.Connection, source_ids: list[int]) -> list[str]:
    if not source_ids:
        return []
    marks = ",".join("?" for _ in source_ids)
    rows = con.execute(
        f"SELECT name FROM table_columns WHERE source_id IN ({marks}) "
        "GROUP BY normalized_name ORDER BY MIN(ordinal), name",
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

    if re.search(r"尚未退出|未退出|仍持有|持有中", question):
        field = _first_column(con, "目前余额", source_ids)
        if field:
            filters.append(QueryFilter(field, "gt", 0))
        else:
            field = _first_column(con, "退出时间", source_ids)
            if field:
                filters.append(QueryFilter(field, "is_null", None))
    elif re.search(r"已退出|已经退出", question):
        field = _first_column(con, "目前余额", source_ids)
        if field:
            filters.append(QueryFilter(field, "eq", 0))
        else:
            field = _first_column(con, "退出时间", source_ids)
            if field:
                filters.append(QueryFilter(field, "not_null", None))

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
    hints: list[str] = []
    if "退出" in question:
        hints.extend(("退出", "已退出", "目前余额", "延期"))
    if "收益" in question:
        hints.extend(("收益", "IRR", "收益率"))
    if "行业" in question:
        hints.append("行业")
    if "金额" in question:
        hints.extend(("投资金额", "已退出金额"))
    for candidate in available_fields(con, source_ids):
        if candidate not in select and any(hint in candidate for hint in hints):
            select.append(candidate)
    if lookup and re.search(r"信息|详情|资料|情况|数据", question):
        for candidate in available_fields(con, source_ids):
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


VALID_OPERATORS = {
    "eq", "ne", "contains", "starts_with", "in",
    "gt", "gte", "lt", "lte", "between",
    "is_null", "not_null", "year",
}
VALID_INTENTS = {"list", "count", "sum", "min", "max", "avg", "distinct"}


def _validate_plan(con: sqlite3.Connection, plan: QueryPlan) -> None:
    if plan.intent not in VALID_INTENTS:
        raise ValueError(f"unsupported intent: {plan.intent}")
    if plan.limit <= 0 or not plan.source_ids:
        raise ValueError("invalid query bounds")
    for item in plan.filters:
        if item.op not in VALID_OPERATORS:
            raise ValueError(f"unsupported operator: {item.op}")
        if not resolve_column(con, item.column, list(plan.source_ids)):
            raise ValueError(f"unknown column: {item.column}")
    for name in plan.select:
        if not resolve_column(con, name, list(plan.source_ids)):
            raise ValueError(f"unknown projection: {name}")


def _condition(con: sqlite3.Connection, item: QueryFilter,
               source_ids: list[int]) -> tuple[str, list]:
    refs = resolve_column(con, item.column, source_ids)
    clauses: list[str] = []
    params: list = []
    for ref in refs:
        base = "tc.id=?"
        args: list = [ref.column_id]
        if item.op == "eq":
            clauses.append(f"({base} AND (tv.text_norm=? OR tv.number_value=?))")
            args.extend([_normalize(str(item.value)), _number_or_none(item.value)])
        elif item.op == "ne":
            clauses.append(f"({base} AND tv.text_norm<>?)")
            args.append(_normalize(str(item.value)))
        elif item.op == "contains":
            clauses.append(f"({base} AND instr(tv.text_norm, ?) > 0)")
            args.append(_normalize(str(item.value)))
        elif item.op == "starts_with":
            clauses.append(f"({base} AND substr(tv.text_norm,1,length(?))=?)")
            args.extend([_normalize(str(item.value)), _normalize(str(item.value))])
        elif item.op == "in":
            values = list(item.value) if isinstance(item.value, (list, tuple, set)) else []
            if values:
                marks = ",".join("?" for _ in values)
                clauses.append(f"({base} AND tv.text_norm IN ({marks}))")
                args.extend(_normalize(str(value)) for value in values)
        elif item.op in {"gt", "gte", "lt", "lte"}:
            sql_op = {"gt": ">", "gte": ">=", "lt": "<", "lte": "<="}[item.op]
            clauses.append(f"({base} AND tv.number_value {sql_op} ?)")
            args.append(_number_or_none(item.value))
        elif item.op == "between":
            values = list(item.value) if isinstance(item.value, (list, tuple)) else []
            if len(values) == 2:
                clauses.append(f"({base} AND tv.number_value BETWEEN ? AND ?)")
                args.extend([_number_or_none(values[0]), _number_or_none(values[1])])
        elif item.op == "is_null":
            clauses.append(f"({base} AND (tv.text_norm='' OR tv.text_norm IS NULL))")
        elif item.op == "not_null":
            clauses.append(f"({base} AND tv.text_norm<>'')")
        elif item.op == "year":
            clauses.append(
                f"({base} AND (substr(tv.date_value,1,4)=? "
                "OR tv.text_norm LIKE ? OR tv.text_norm LIKE ?))"
            )
            year = str(item.value)
            args.extend([year, f"{year}-%", f"{year}/%"])
        params.extend(args)
    if not clauses:
        raise ValueError(f"invalid filter: {item.column} {item.op}")
    return "(" + " OR ".join(clauses) + ")", params


def _number_or_none(value: object) -> float | None:
    try:
        return float(str(value).replace(",", "").replace("%", ""))
    except (TypeError, ValueError):
        return None


def _matching_records(con: sqlite3.Connection,
                      plan: QueryPlan) -> list[tuple]:
    source_marks = ",".join("?" for _ in plan.source_ids)
    conditions: list[str] = []
    params: list = list(plan.source_ids)
    for item in plan.filters:
        query, values = _condition(con, item, list(plan.source_ids))
        conditions.append(
            "EXISTS (SELECT 1 FROM table_values tv "
            "JOIN table_columns tc ON tc.id=tv.column_id "
            "WHERE tv.record_id=tr.id AND tc.source_id=tr.source_id AND "
            + query + ")"
        )
        params.extend(values)
    sql = (
        "SELECT tr.id,tr.source_id,tr.row_number,tr.record_hash,tr.display_json,"
        "ts.table_key,ts.title,ts.sheet_name,d.path "
        "FROM table_records tr JOIN table_sources ts ON ts.id=tr.source_id "
        "JOIN documents d ON d.id=ts.doc_id "
        f"WHERE tr.source_id IN ({source_marks})"
    )
    if conditions:
        sql += " AND " + " AND ".join(conditions)
    sql += " ORDER BY tr.source_id,tr.row_number"
    return con.execute(sql, params).fetchall()


def _aggregate_value(records: list[tuple], plan: QueryPlan) -> float | None:
    if plan.intent in {"count", "list", "distinct"}:
        return None
    target = plan.select[-1] if len(plan.select) > 1 else (
        plan.filters[0].column if plan.filters else "项目名称")
    numbers: list[float] = []
    for record in records:
        display = json.loads(record[4] or "{}")
        value = _number_or_none(str(display.get(target, "")))
        if value is not None:
            numbers.append(value)
    if not numbers:
        return None
    if plan.intent == "sum":
        return sum(numbers)
    if plan.intent == "min":
        return min(numbers)
    if plan.intent == "max":
        return max(numbers)
    if plan.intent == "avg":
        return sum(numbers) / len(numbers)
    return None


def execute_plan(con: sqlite3.Connection, plan: QueryPlan) -> StructuredResult:
    """Execute a validated plan using parameterized SQL."""

    _validate_plan(con, plan)
    records = _matching_records(con, plan)
    count = len(records)
    record_keys = tuple(
        (str(record[6]), str(record[5]), str(record[3]))
        for record in records
    )
    if plan.intent == "count":
        return StructuredResult("count", count, (), plan, False, record_keys)
    if plan.intent in {"sum", "min", "max", "avg"}:
        value = _aggregate_value(records, plan)
        row = {"value": value, "field": plan.select[-1]}
        return StructuredResult(
            plan.intent, count, (row,), plan, False, record_keys)
    page = records[:plan.limit]
    rows: list[dict] = []
    for record in page:
        display = json.loads(record[4] or "{}")
        row = {name: display.get(name, "") for name in plan.select}
        row.update({
            "_record_id": int(record[0]),
            "_source_id": int(record[1]),
            "_row_number": int(record[2]),
            "_record_hash": str(record[3]),
            "_table_key": str(record[5]),
            "_title": str(record[6]),
            "_sheet_name": str(record[7]),
            "_path": str(record[8]),
        })
        rows.append(row)
    if plan.intent == "distinct":
        rows = list({json.dumps(row, sort_keys=True, ensure_ascii=False): row
                     for row in rows}.values())
    return StructuredResult(
        plan.intent, count, tuple(rows), plan, count > len(rows),
        record_keys)


def _llm_enabled() -> bool:
    return (os.environ.get("KB_TABLE_LLM_PLANNER") or "").strip().lower() in {
        "1", "true", "yes", "on",
    }


def plan_query_with_llm(con: sqlite3.Connection, question: str,
                        source_ids: list[int]) -> QueryPlan | None:
    """Ask the model for a validated query object, never executable SQL."""

    if not _llm_enabled() or not source_ids:
        return None
    fields = available_fields(con, source_ids)
    if not fields:
        return None
    prompt = {
        "question": question,
        "columns": fields,
        "aliases": FIELD_ALIASES,
        "allowed_operators": sorted(VALID_OPERATORS),
        "allowed_intents": sorted(VALID_INTENTS),
    }
    messages = [
        {
            "role": "system",
            "content": (
                "Return exactly one JSON object describing a read-only table query. "
                "Never return SQL. Use only listed columns, operators, and intents."
            ),
        },
        {
            "role": "user",
            "content": json.dumps(prompt, ensure_ascii=False),
        },
    ]
    try:
        raw = llm._chat(messages, temperature=0, max_tokens=1200, scope="internal")  # noqa: SLF001
        text = raw.strip()
        if text.startswith("```"):
            text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.I)
            text = re.sub(r"\s*```$", "", text)
        payload = json.loads(text)
        intent = str(payload.get("intent") or "")
        filters: list[QueryFilter] = []
        for item in payload.get("filters") or []:
            refs = resolve_column(con, str(item.get("column") or ""), source_ids)
            operator = str(item.get("op") or "")
            if not refs or operator not in VALID_OPERATORS:
                return None
            filters.append(QueryFilter(refs[0].name, operator, item.get("value")))
        select: list[str] = []
        for name in payload.get("select") or ["项目名称"]:
            refs = resolve_column(con, str(name), source_ids)
            if not refs:
                return None
            if refs[0].name not in select:
                select.append(refs[0].name)
        if intent not in VALID_INTENTS or not filters:
            return None
        try:
            limit = min(100, max(1, int(payload.get("limit") or 100)))
        except (TypeError, ValueError):
            limit = 100
        plan = QueryPlan(
            intent=intent,
            source_ids=tuple(source_ids),
            filters=tuple(filters),
            select=tuple(select),
            sort=tuple((filters[0].column, "asc"),),
            limit=limit,
        )
        _validate_plan(con, plan)
        return plan
    except Exception:  # noqa: BLE001 - any planner failure falls back to RAG
        return None
