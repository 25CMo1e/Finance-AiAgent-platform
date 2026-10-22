"""Normalize iFinD MCP stock responses into a stable financial snapshot."""

from __future__ import annotations

import re
from typing import Iterable

from .mcp_parser import parse_markdown_tables, parse_quantity, unwrap_mcp_result


_A_SHARE = re.compile(r"^(?:SH|SZ|BJ)?(\d{6})(?:\.(?:SH|SZ|BJ))?$", re.I)
_HK_SHARE = re.compile(r"^(\d{4,5})(?:\.HK)?$", re.I)

FINANCIAL_ALIASES = {
    "revenue": ("营业收入",),
    "total_revenue": ("营业总收入",),
    "gross_profit": ("毛利",),
    "op_profit": ("营业利润",),
    "net_profit": (
        "归属于母公司所有者的净利润",
        "归属母公司股东的净利润",
    ),
    "total_assets": ("资产总计", "总资产"),
    "total_liabilities": ("负债合计", "总负债"),
    "cash": ("货币资金",),
    "interest_bearing_debt": ("带息债务",),
    "net_debt": ("净债务",),
}

FLOW_FIELDS = (
    "revenue",
    "total_revenue",
    "gross_profit",
    "op_profit",
    "net_profit",
)
BALANCE_FIELDS = (
    "total_assets",
    "total_liabilities",
    "cash",
    "interest_bearing_debt",
    "net_debt",
)
_NUMERIC_ALIASES = {
    alias
    for aliases in FINANCIAL_ALIASES.values()
    for alias in aliases
} | {
    "总股本",
    "股本总数",
    "收盘价",
    "最新价",
    "市盈率",
    "市盈率TTM",
    "市净率",
}


def _header_stem(value: str) -> str:
    text = str(value or "").strip()
    text = re.sub(r"[（(][^）)]*[）)]", "", text)
    return re.sub(r"\s+", "", text).replace("：", "").replace(":", "")


def _row_value(row: dict, aliases: Iterable[str]):
    wanted = {_header_stem(alias) for alias in aliases}
    for key, value in row.items():
        if _header_stem(key) in wanted:
            return value
    return None


def normalize_code(value: str) -> str:
    raw = str(value or "").strip().upper().replace(" ", "")
    match = _A_SHARE.fullmatch(raw)
    if match:
        digits = match.group(1)
        suffix = "SH" if digits[0] in "69" else "BJ" if digits[0] in "48" else "SZ"
        return f"{digits}.{suffix}"
    if raw.endswith(".HK"):
        return raw
    hk = _HK_SHARE.fullmatch(raw)
    if hk and len(hk.group(1)) == 5:
        return f"{hk.group(1)}.HK"
    return raw


def _currency(code: str) -> str:
    raw = str(code or "").upper()
    if raw.endswith((".SH", ".SZ", ".BJ")):
        return "CNY"
    if raw.endswith(".HK"):
        return "HKD"
    return "USD"


def _period(value: str) -> str:
    return str(value or "").replace("-", "")[:8]


class MCPFinanceService:
    """Thin canonical layer over naturally queried MCP data."""

    def __init__(self, client) -> None:
        self.client = client

    def _call(self, server_type: str, tool_name: str, params: dict) -> dict:
        return unwrap_mcp_result(
            self.client.call_tool(server_type, tool_name, params)
        )

    @staticmethod
    def _answer_text(payload: dict) -> str:
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        answer = data.get("answer")
        if isinstance(answer, str):
            return answer
        text = payload.get("text")
        if isinstance(text, str):
            return text
        return ""

    def extract_row_for_code(self, mcp_result: dict, code: str) -> dict:
        payload = unwrap_mcp_result(mcp_result)
        text = self._answer_text(payload)
        target = normalize_code(code)
        merged: dict = {}
        for table in parse_markdown_tables(text):
            for row in table:
                row_code = normalize_code(
                    str(_row_value(row, ("证券代码", "股票代码")) or "")
                )
                if row_code != target:
                    continue
                for key, value in row.items():
                    if value not in ("", None, "\t"):
                        parsed = (
                            parse_quantity(value)
                            if _header_stem(key) in _NUMERIC_ALIASES
                            else None
                        )
                        merged[key] = parsed if parsed is not None else value
        return merged

    def financial_values(self, row: dict) -> dict:
        return {
            name: parse_quantity(_row_value(row, aliases))
            for name, aliases in FINANCIAL_ALIASES.items()
        }

    def fetch_period(self, code: str, period: str) -> dict:
        code = normalize_code(code)
        period = _period(period)
        display = f"{period[:4]}-{period[4:6]}-{period[6:8]}"
        query = (
            f"{code}在{display}的营业收入、营业总收入、毛利、营业利润、"
            "归属于母公司所有者的净利润、资产总计、负债合计、货币资金、"
            "带息债务、净债务"
        )
        payload = self._call(
            "stock", "get_stock_financials", {"query": query}
        )
        row = self.extract_row_for_code(payload, code)
        values = self.financial_values(row)
        missing = [name for name, value in values.items() if value is None]
        if missing:
            labels = "、".join(FINANCIAL_ALIASES[name][0] for name in missing)
            try:
                fallback = self._call(
                    "stock",
                    "get_stock_financials",
                    {"query": f"{code}在{display}的{labels}"},
                )
                fallback_row = self.extract_row_for_code(fallback, code)
                for name, value in self.financial_values(fallback_row).items():
                    if value is not None:
                        values[name] = value
            except Exception:
                pass
        return {
            "code": code,
            "name": str(_row_value(row, ("证券简称", "股票简称")) or ""),
            "currency": _currency(code),
            "period": period,
            "fields": values,
            "raw_text": self._answer_text(payload),
            "sources": ["MCP:stock:get_stock_financials"],
        }

    def fetch_snapshot(
        self,
        code: str,
        period: str,
        trade_date: str,
    ) -> dict:
        code = normalize_code(code)
        period_result = self.fetch_period(code, period)
        date = str(trade_date or "").replace("-", "")
        shares_result = self._call(
            "stock",
            "get_stock_shareholders",
            {"query": f"{code}在{date}的总股本"},
        )
        shares_row = self.extract_row_for_code(shares_result, code)
        shares = parse_quantity(
            _row_value(shares_row, ("总股本", "股本总数"))
        )

        market_result = self._call(
            "stock",
            "get_stock_performance",
            {"query": f"{code}在{date}的收盘价、市盈率TTM、市净率"},
        )
        market_row = self.extract_row_for_code(market_result, code)
        market = {
            "close": parse_quantity(
                _row_value(market_row, ("收盘价", "最新价"))
            ),
            "shares": shares,
            "pe": parse_quantity(_row_value(market_row, ("市盈率TTM", "市盈率"))),
            "pb": parse_quantity(_row_value(market_row, ("市净率",))),
        }

        info_result = self._call(
            "stock",
            "get_stock_info",
            {"query": f"{code}的所属行业和主营业务"},
        )
        info_row = self.extract_row_for_code(info_result, code)
        industry = str(
            _row_value(info_row, ("所属同花顺行业", "所属行业", "行业"))
            or ""
        )
        business = str(
            _row_value(info_row, ("主营业务", "主营业务简介")) or ""
        )

        fields = period_result["fields"]
        return {
            "code": code,
            "name": period_result["name"],
            "currency": period_result["currency"],
            "period": _period(period),
            "trade_date": str(trade_date),
            "flow": {name: fields.get(name) for name in FLOW_FIELDS},
            "balance": {name: fields.get(name) for name in BALANCE_FIELDS},
            "market": market,
            "industry": industry,
            "business": business,
            "sources": [
                "MCP:stock:get_stock_financials",
                "MCP:stock:get_stock_shareholders",
                "MCP:stock:get_stock_performance",
                "MCP:stock:get_stock_info",
            ],
        }

    def fetch_industry(self, code: str) -> str:
        code = normalize_code(code)
        payload = self._call(
            "stock",
            "get_stock_info",
            {"query": f"{code}的所属行业"},
        )
        row = self.extract_row_for_code(payload, code)
        return str(
            _row_value(row, ("所属同花顺行业", "所属行业", "行业")) or ""
        )

    def fetch_fx(self, currency: str, date: str) -> dict:
        currency = str(currency or "").upper()
        if currency == "USD":
            return {"currency": "USD", "rate": 1.0, "date": date, "source": "identity"}
        labels = {"CNY": "美元兑人民币", "HKD": "美元兑港币"}
        label = labels.get(currency)
        if not label:
            return {"currency": currency, "rate": None, "date": date, "source": "MCP:edb"}
        payload = self._call(
            "edb",
            "get_edb_data",
            {"query": f"{label}中间价 {date}"},
        )
        text = self._answer_text(payload)
        tables = parse_markdown_tables(text)
        if not tables or not tables[0]:
            return {"currency": currency, "rate": None, "date": date, "source": "MCP:edb"}
        row = tables[0][0]
        rate = None
        date_value = date
        for key, value in row.items():
            stem = _header_stem(key)
            if "日期" in stem:
                date_value = str(value)
            elif label in stem or "中间价" in stem:
                rate = parse_quantity(value)
        return {
            "currency": currency,
            "rate": rate,
            "date": date_value,
            "source": "MCP:edb:get_edb_data",
        }

    def resolve_company(self, name_or_code: str) -> dict:
        raw = str(name_or_code or "").strip()
        if not raw:
            raise ValueError("company name or code is required")
        code = normalize_code(raw)
        if re.fullmatch(r"\d{6}\.(?:SH|SZ|BJ)", code):
            return {"code": code, "name": "", "market": "CN", "source": "input"}

        payload = self._call(
            "stock",
            "search_stocks",
            {"query": raw},
        )
        text = self._answer_text(payload)
        for table in parse_markdown_tables(text):
            for row in table:
                found = normalize_code(
                    str(_row_value(row, ("股票代码", "证券代码")) or "")
                )
                if re.fullmatch(r"\d{6}\.(?:SH|SZ|BJ)", found):
                    return {
                        "code": found,
                        "name": str(_row_value(row, ("股票简称", "证券简称")) or raw),
                        "market": "CN",
                        "source": "MCP:stock:search_stocks",
                    }
        return {
            "code": code if code != raw else "",
            "name": raw,
            "market": "",
            "source": "MCP:stock:search_stocks",
        }
