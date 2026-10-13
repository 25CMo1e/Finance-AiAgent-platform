"""Valuation and benchmarking calculations.

All money inputs are in billions of US dollars; ratios returned are unitless
multiples or percent values (e.g. 21.9 means 21.9x, 50.4 means 50.4%).
"""

from __future__ import annotations

from statistics import median
from typing import Optional

from .models import AnalysisInput, Company, Scenario


def _num(v: Optional[float]) -> Optional[float]:
    return None if v is None else round(float(v), 1)


def _money(v: Optional[float]) -> Optional[float]:
    """Money in $B: keep two decimals below 1 (small/private companies)."""

    if v is None:
        return None
    v = float(v)
    return round(v, 2) if abs(v) < 1 else round(v, 1)


def median_of(values: list[Optional[float]]) -> Optional[float]:
    clean = [v for v in values if v is not None]
    if not clean:
        return None
    return round(median(clean), 1)


def is_ev_multiple(key: str) -> bool:
    """这个指标名是不是由 EV 派生的倍数。

    用 ``ev_`` 前缀统一判定，而不是写死一张清单：以后新增 EV/EBITDA、EV/FCF 之类的
    指标会自动纳入金融业排除规则，不用回头改这里。``rule_of_40``、``growth``、
    ``op_margin`` 这些不含 EV 的指标不受影响。
    """

    return key.startswith("ev_")


def ev_applicable(c: Company) -> bool:
    """这家公司的 EV 倍数能不能进统计。默认适用，金融企业被标为不适用。"""

    return bool(getattr(c, "ev_multiple_applicable", True))


def _stat(group: list[Company], attr: str) -> dict:
    """某个指标在组内的样本情况：样本量 / 中位数 / 命中与缺失的公司。

    刻意把"样本量"和"缺失名单"一起返回——只报一个中位数、不说覆盖了几家，
    读者没法判断这个中位数可不可信（例如 PE 只有 2 家有时，中位数意义有限）。
    """

    pairs = [(c, getattr(c, attr, None)) for c in group]
    present = [value for _, value in pairs if value is not None]
    return {
        "n": len(present),
        "total": len(pairs),
        "median": median_of(present),
        "present": [c.name for c, value in pairs if value is not None],
        "missing": [c.name for c, value in pairs if value is None],
    }


def median_by_group(group: list[Company], key: str) -> Optional[float]:
    """组内某指标的中位数。

    两条硬规则：
    1. EV 派生倍数（``ev_*``）剔除金融企业——它们不是"没数据"，而是**口径不适用**；
    2. 缺失值（None）一律不进样本，**绝不当 0**。
    所以既不会有金融企业拉低中位数，也不会有假的 0 把中位数拽下来。
    """

    pool = [c for c in group if not is_ev_multiple(key) or ev_applicable(c)]
    return median_of([getattr(c, key, None) for c in pool])


def compute_metrics(inp: AnalysisInput) -> dict:
    """Compute per-company multiples and group medians."""

    core = [c for c in inp.companies if c.group == "core"]
    public = [c for c in inp.companies if c.group in ("core", "adjacent")]
    adjacent = [c for c in inp.companies if c.group == "adjacent"]

    def _row(c: Company) -> dict:
        return {
            "ticker": c.ticker,
            "name": c.name,
            "group": c.group,
            "market_cap": _money(c.market_cap),
            "ev": _money(c.ev),
            "ltm_revenue": None if c.ltm_revenue is None else round(c.ltm_revenue, 2),
            "gross_margin": None if c.gross_margin is None else round(c.gross_margin * 100, 1),
            "growth": None if c.growth is None else round(c.growth * 100, 1),
            "op_margin": None if c.op_margin is None else round(c.op_margin * 100, 1),
            "ev_revenue": _num(c.ev_revenue),
            "ev_gross_profit": _num(c.ev_gross_profit),
            "rule_of_40": _num(c.rule_of_40),
            "growth_adjusted": None if c.growth_adjusted is None else round(c.growth_adjusted, 2),
            "est_gross_margin": c.est_gross_margin,
            "notes": c.notes,
            "data_quality": c.data_quality,
            "industry": c.industry,
            "financial_sector": c.financial_sector,
            # EV 倍数照算照显示（审计/展示用），但是否参与统计由这个标记决定
            "ev_multiple_applicable": ev_applicable(c),
            "ev_exclusion_reason": c.ev_exclusion_reason,
            "pe": None if c.pe is None else round(c.pe, 1),
            "pb": None if c.pb is None else round(c.pb, 2),
        }

    rows = [_row(c) for c in inp.companies]
    core_rows = [_row(c) for c in core]
    adjacent_rows = [_row(c) for c in adjacent]

    def _median_group(group: list[Company], key: str) -> Optional[float]:
        return median_by_group(group, key)

    result = {
        "rows": rows,
        "core": core_rows,
        "adjacent": adjacent_rows,
        "core_median": {
            "ev_revenue": _median_group(core, "ev_revenue"),
            "ev_gross_profit": _median_group(core, "ev_gross_profit"),
            "rule_of_40": _median_group(core, "rule_of_40"),
        },
        "all_median": {
            "ev_revenue": _median_group(public, "ev_revenue"),
            "ev_gross_profit": _median_group(public, "ev_gross_profit"),
            "rule_of_40": _median_group(public, "rule_of_40"),
        },
        "all_ex_pltr_median": {
            "ev_revenue": _median_group(
                [c for c in public if c.ticker != "PLTR"], "ev_revenue"
            ),
            "ev_gross_profit": _median_group(
                [c for c in public if c.ticker != "PLTR"], "ev_gross_profit"
            ),
            "rule_of_40": _median_group(
                [c for c in public if c.ticker != "PLTR"], "rule_of_40"
            ),
        },
        # 报告要用：谁被排除、为什么、原始 EV 是多少（保留供审计/展示）
        "ev_excluded": [
            {
                "ticker": c.ticker,
                "name": c.name,
                "group": c.group,
                "industry": c.industry,
                "financial_sector": c.financial_sector,
                "reason": c.ev_exclusion_reason,
                "ev": _money(c.ev),
                "ev_revenue": _num(c.ev_revenue),
                "ev_gross_profit": _num(c.ev_gross_profit),
            }
            for c in inp.companies if not ev_applicable(c)
        ],
        # 金融企业适用的指标：样本量 / 中位数 / 缺失名单
        "pe_stat": _stat(public, "pe"),
        "pb_stat": _stat(public, "pb"),
    }
    return result


def scenario_implied_values(inp: AnalysisInput) -> list[dict]:
    """Convert EV/Revenue scenario multiples into implied equity value/share."""

    target = next((c for c in inp.companies if c.ticker == inp.target_ticker), None)
    if target is None or not inp.scenarios:
        return []
    ltm = target.ltm_revenue or 0.0
    shares = inp.shares_outstanding
    net_debt = inp.net_debt or 0.0

    out = []
    for s in inp.scenarios:
        # The "current pricing" scenario should equal the observed EV rather
        # than multiple x LTM revenue (which is only an approximation).
        if "当前" in s.name and target.ev is not None:
            ev = target.ev
        else:
            ev = s.multiple * ltm
        equity = ev - net_debt
        per_share = equity / shares if shares else 0.0
        pct = (per_share / inp.reference_price - 1.0) * 100 if inp.reference_price else 0.0
        out.append(
            {
                "name": s.name,
                "multiple": s.multiple,
                "rationale": s.rationale,
                "ev": round(ev, 1),
                "per_share": round(per_share),
                "pct": round(pct),
            }
        )
    return out
