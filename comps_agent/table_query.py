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
