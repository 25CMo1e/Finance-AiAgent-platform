"""Deterministic financial normalization and peer-comparison calculations."""

from __future__ import annotations

import time
from typing import Optional

from .metrics import compute_metrics
from .models import AnalysisInput, Company, classify_financial


QUARTER_PREVIOUS = {
    "0630": "0331",
    "0930": "0630",
    "1231": "0930",
}
_DISCLOSURE_DEADLINE = {
    "0331": (4, 30, 0),
    "0630": (8, 31, 0),
    "0930": (10, 31, 0),
    "1231": (4, 30, 1),
}


def latest_report_period(today: str = "") -> str:
    """Return the latest report period whose legal disclosure deadline passed."""

    if not today:
        today = time.strftime("%Y-%m-%d")
    year, month, day = (int(item) for item in today.split("-")[:3])
    best = ""
    for candidate_year in (year - 1, year):
        for suffix, (deadline_month, deadline_day, year_offset) in (
            _DISCLOSURE_DEADLINE.items()
        ):
            if (year, month, day) >= (
                candidate_year + year_offset,
                deadline_month,
                deadline_day,
            ):
                best = max(best, f"{candidate_year}{suffix}")
    return best


def ttm_from_periods(
    values_by_period: dict[str, float | None],
    period: str,
) -> float | None:
    year = int(period[:4])
    current = values_by_period.get(period)
    prior_year_end = values_by_period.get(f"{year - 1}1231")
    prior_same_period = values_by_period.get(f"{year - 1}{period[4:]}")
    if current is None or prior_year_end is None or prior_same_period is None:
        return None
    return float(current) + float(prior_year_end) - float(prior_same_period)


def latest_single_quarter(
    values_by_period: dict[str, float | None],
    period: str,
) -> float | None:
    current = values_by_period.get(period)
    if current is None:
        return None
    monitor = period[4:]
    if monitor == "0331":
        return float(current)
    previous = values_by_period.get(f"{period[:4]}{QUARTER_PREVIOUS[monitor]}")
    if previous is None:
        return None
    return float(current) - float(previous)


def _is_rate(value) -> bool:
    try:
        return float(value) > 0
    except (TypeError, ValueError):
        return False


def _series(periods: dict, key: str) -> dict[str, Optional[float]]:
    out = {}
    for period, values in (periods or {}).items():
        if not isinstance(values, dict):
            continue
        value = values.get(key)
        if key == "revenue" and value is None:
            value = values.get("total_revenue")
        out[str(period)] = float(value) if isinstance(value, (int, float)) else None
    return out


def _growth(periods: dict, period: str) -> float | None:
    revenue = _series(periods, "revenue")
    current = latest_single_quarter(revenue, period)
    year = int(period[:4])
    prior_period = f"{year - 1}{period[4:]}"
    prior = latest_single_quarter(revenue, prior_period)
    if current is None or prior in (None, 0):
        return None
    return current / prior - 1.0


def _ratio(numerator, denominator):
    if numerator is None or denominator in (None, 0):
        return None
    return float(numerator) / float(denominator)


def build_comps_dataset(
    companies: list[dict],
    fx_by_currency: dict[str, dict],
) -> dict:
    """Convert normalized MCP snapshots into USD-billion calculation inputs."""

    rows = []
    missing_fx: set[str] = set()
    for company in companies:
        period = str(company.get("period") or "")
        periods = company.get("periods") or {}
        currency = str(company.get("currency") or "USD").upper()
        fx = 1.0 if currency == "USD" else (
            (fx_by_currency.get(currency) or {}).get("rate")
        )
        rate = float(fx) if _is_rate(fx) else None
        if rate is None:
            missing_fx.add(currency)

        ttm = {
            key: ttm_from_periods(_series(periods, key), period)
            for key in ("revenue", "gross_profit", "op_profit", "net_profit")
        }
        balance = company.get("balance") or {}
        market = company.get("market") or {}
        cash = balance.get("cash")
        debt = balance.get("interest_bearing_debt")
        net_debt = balance.get("net_debt")
        if net_debt is None and (cash is not None or debt is not None):
            net_debt = float(debt or 0.0) - float(cash or 0.0)

        def usd_b(value):
            if value is None or not rate:
                return None
            return float(value) / rate / 1e9

        shares = market.get("shares")
        close = market.get("close")
        market_cap_b = (
            float(close) * float(shares) / rate / 1e9
            if close is not None and shares is not None and rate else None
        )
        net_debt_b = usd_b(net_debt)
        ev_b = (
            market_cap_b + net_debt_b
            if market_cap_b is not None and net_debt_b is not None else None
        )
        revenue_b = usd_b(ttm["revenue"])
        gross_margin = _ratio(ttm["gross_profit"], ttm["revenue"])
        op_margin = _ratio(ttm["op_profit"], ttm["revenue"])
        industry = str(company.get("industry") or "")
        financial = classify_financial(
            industry,
            name=str(company.get("name") or ""),
            business=str(company.get("business") or ""),
        )
        row = {
            "role": company.get("role") or "peer",
            "code": company.get("code"),
            "name": company.get("name") or company.get("code"),
            "period": period,
            "trade_date": company.get("trade_date"),
            "currency": currency,
            "fx": rate,
            "market_cap": market_cap_b,
            "ev": ev_b,
            "ltm_revenue": revenue_b,
            "gross_margin": gross_margin,
            "op_margin": op_margin,
            "growth": _growth(periods, period),
            "shares": float(shares) / 1e9 if shares is not None else None,
            "price_usd": float(close) / rate if close is not None and rate else None,
            "net_debt": net_debt_b,
            "industry": industry,
            "financial_sector": financial,
            "ev_multiple_applicable": not bool(financial),
            "ev_exclusion_reason": (
                f"金融业（{financial}）不适用企业价值倍数" if financial else ""
            ),
            "pe": market.get("pe"),
            "pb": market.get("pb"),
            "sources": list(company.get("sources") or []),
        }
        rows.append(row)

    return {
        "rows": rows,
        "missing_fx": sorted(missing_fx),
        "period": next((row["period"] for row in rows if row.get("period")), ""),
        "trade_date": next(
            (row["trade_date"] for row in rows if row.get("trade_date")), ""
        ),
    }


def calculate_comps(dataset: dict) -> dict:
    rows = dataset.get("rows") or []
    companies = []
    for row in rows:
        companies.append(
            Company(
                ticker=str(row.get("code") or row.get("name") or ""),
                name=str(row.get("name") or row.get("code") or ""),
                group="core",
                market_cap=row.get("market_cap"),
                ev=row.get("ev"),
                ltm_revenue=row.get("ltm_revenue"),
                gross_margin=row.get("gross_margin"),
                growth=row.get("growth"),
                op_margin=row.get("op_margin"),
                data_quality="同花顺 MCP",
                industry=str(row.get("industry") or ""),
                financial_sector=str(row.get("financial_sector") or ""),
                ev_multiple_applicable=bool(row.get("ev_multiple_applicable", True)),
                ev_exclusion_reason=str(row.get("ev_exclusion_reason") or ""),
                pe=row.get("pe"),
                pb=row.get("pb"),
            )
        )
    if not companies:
        raise ValueError("comps dataset has no companies")
    target = companies[0]
    target_row = rows[0]
    inp = AnalysisInput(
        companies=companies,
        target_ticker=target.ticker,
        target_name=target.name,
        target_listed=True,
        shares_outstanding=float(target_row.get("shares") or 0.0),
        net_debt=float(target_row.get("net_debt") or 0.0),
        reference_price=float(target_row.get("price_usd") or 0.0),
        as_of=str(dataset.get("trade_date") or ""),
    )
    return {
        "analysis_input": inp,
        "metrics": compute_metrics(inp),
        "dataset": dataset,
    }
