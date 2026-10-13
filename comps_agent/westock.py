"""Tencent 自选股 data source (the ``westock`` CLI from @tencent-adm/westock-data).

The SEC/Nasdaq path only covers US registrants, which leaves A-share and Hong
Kong comparables (科大讯飞、拓尔思、声通科技 …) without fundamentals. This
module shells out to the ``westock`` CLI, parses its Markdown tables and maps
the fields onto the same shape :func:`comps_agent.web.sec_fundamentals` returns,
so the rest of the pipeline does not care where a number came from.

Amounts are converted to USD so they can sit in the same table as US comps; the
conversion is flagged in the row's data-quality string.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Optional

# A-share/HK financials are reported in local currency; the comps table is in
# USD billions, so convert (and say so) rather than mixing units. The live rate
# is fetched from westock's FX quotes (see ``usd_rate``); these are only the
# fallback when that lookup is unavailable.
FX_FALLBACK = {"CNY": 7.2, "HKD": 7.8, "USD": 1.0}
_FX_CODES = {"CNY": "fxUSDCNY", "HKD": "fxUSDHKD"}
_FX_CACHE: dict[str, tuple[float, str, bool]] = {}

CN_SUFFIX = ("sh", "sz", "bj")
TIMEOUT = 90


def _binary() -> Optional[str]:
    found = shutil.which("westock")
    if found:
        return found
    default = Path.home() / ".local" / "bin" / "westock"
    return str(default) if default.exists() else None


def available() -> bool:
    return _binary() is not None


def run(args: list[str], timeout: int = TIMEOUT) -> Optional[str]:
    """Run one westock sub-command; return stdout, or None on any failure."""

    if not args or any(a is None for a in args):
        return None
    binary = _binary()
    if binary is None:
        return None
    try:
        proc = subprocess.run(
            [binary, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    return proc.stdout


def _num(value) -> Optional[float]:
    if value is None:
        return None
    text = str(value).strip().replace(",", "")
    if text in ("", "-", "--", "None", "null"):
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _parse_table(text: str) -> list[dict]:
    """Parse the first Markdown table in a westock response into dicts."""

    lines = [ln for ln in (text or "").splitlines() if ln.strip().startswith("|")]
    if len(lines) < 2:
        return []

    def cells(line: str) -> list[str]:
        parts = line.strip().strip("|").split("|")
        return [p.strip() for p in parts]

    header = cells(lines[0])
    rows: list[dict] = []
    for line in lines[2:]:  # lines[1] is the |---|---| separator
        values = cells(line)
        if len(values) < len(header):
            values += [""] * (len(header) - len(values))
        rows.append(dict(zip(header, values)))
    return rows


def search_code(name: str) -> Optional[str]:
    """Resolve a company name to a prefixed market code (e.g. sz002230)."""

    if not (name or "").strip():
        return None
    rows = _parse_table(run(["search", name]) or "")
    wanted = (name or "").strip()
    for row in rows:
        code = (row.get("code") or "").strip()
        if code and (row.get("name") or "").strip() == wanted:
            return code
    for row in rows:
        code = (row.get("code") or "").strip()
        if code:
            return code
    return None


def currency_of(code: str) -> str:
    prefix = code[:2].lower()
    if prefix in CN_SUFFIX:
        return "CNY"
    if prefix == "hk":
        return "HKD"
    if prefix == "us":
        return "USD"
    return "CNY"


def usd_rate(currency: str) -> tuple[float, str, bool]:
    """How many units of *currency* one USD buys: ``(rate, quote_date, is_live)``.

    Queried from westock FX quotes (``fxUSDCNY`` / ``fxUSDHKD``) so the
    conversion uses the rate of the day rather than a hard-coded constant.
    Results are cached per process.
    """

    currency = (currency or "USD").upper()
    cached = _FX_CACHE.get(currency)
    if cached is not None:
        return cached

    if currency == "USD":
        result = (1.0, "", True)
    else:
        result = None
        code = _FX_CODES.get(currency)
        if code:
            rows = _parse_table(run(["kline", code, "--period", "day", "--limit", "1"]) or "")
            if rows:
                rate = _num(rows[0].get("last")) or _num(rows[0].get("close"))
                if rate:
                    result = (rate, (rows[0].get("date") or "").strip(), True)
        if result is None:
            result = (FX_FALLBACK.get(currency, 1.0), "", False)

    _FX_CACHE[currency] = result
    return result


_CURRENCY_CN = {"CNY": "人民币", "HKD": "港元", "USD": "美元"}


def quality_label(data: dict) -> str:
    """Data-source label that states the FX rate (and its date) actually used."""

    currency = data.get("currency") or "USD"
    if currency == "USD":
        return "腾讯自选股 westock（财报 TTM，美元口径）"
    rate = data.get("fx") or 0.0
    as_of = data.get("fx_as_of") or ""
    cn = _CURRENCY_CN.get(currency, currency)
    if data.get("fx_live"):
        rate_txt = f"{cn}按 1 美元={rate:g} 实时汇率折算，{as_of or '日期未知'}"
    else:
        rate_txt = f"{cn}按 1 美元={rate:g} 默认汇率折算（实时汇率查询失败，需核对）"
    return f"腾讯自选股 westock（财报 TTM；{rate_txt}）"


def industry(code: str) -> Optional[str]:
    """只要行业标签，比 :func:`fundamentals` 轻得多（只跑一次 ``profile``）。

    用途是给金融业分类提供依据（如 非银金融 / 银行）。返回的是本项目已有的那套
    行业命名，所以调用方可以直接拿它去比 :data:`models.FINANCIAL_INDUSTRIES`，
    不用再维护第二套行业表。
    """

    if not (code or "").strip():
        return None
    rows = _parse_table(run(["profile", code]) or "")
    if not rows:
        return None
    return (rows[0].get("industry") or "").strip() or None


def fundamentals(code: str) -> Optional[dict]:
    """Revenue / margin / growth / share count / net debt for one code.

    Returns ``None`` when westock has nothing usable, so callers can fall back
    to search + model extraction.
    """

    if not (code or "").strip():
        return None
    income_rows = _parse_table(run(["finance", code, "--type", "income", "--limit", "1"]) or "")
    if not income_rows:
        return None
    income = income_rows[0]
    currency = currency_of(code)
    fx, fx_as_of, fx_live = usd_rate(currency)

    revenue_raw = _num(income.get("OperatingRevenueTTM")) or _num(income.get("TotalOperatingRevenue"))
    if not revenue_raw:
        return None
    revenue_b = revenue_raw / fx / 1e9

    gross_margin = _num(income.get("GrossIncomeRatio"))
    growth = _num(income.get("OperatingRevenueGrowRate_Q"))
    op_profit = _num(income.get("OperatingProfitTTM"))
    op_margin = (op_profit / revenue_raw * 100.0) if (op_profit is not None and revenue_raw) else None

    balance = (_parse_table(run(["finance", code, "--type", "balance", "--limit", "1"]) or "") or [{}])[0]
    debt = _num(balance.get("InterestBearDebt"))
    cash = _num(balance.get("CashEquivalents"))
    net_debt = ((debt or 0.0) - (cash or 0.0)) if (debt is not None or cash is not None) else None

    profile = (_parse_table(run(["profile", code]) or "") or [{}])[0]
    shares = None
    # A 股注册资本按万元、面值 1 元 → 股数 ≈ 注册资本(万元) × 1e4
    reg = _num(profile.get("regCapital"))
    if reg and currency == "CNY":
        shares = reg * 1e4

    price = None
    kline = _parse_table(run(["kline", code, "--period", "day", "--limit", "1"]) or "")
    if kline:
        price = _num(kline[0].get("last")) or _num(kline[0].get("close"))

    market_cap_b = (price * shares / fx / 1e9) if (price and shares) else None

    return {
        "code": code,
        "name": (profile.get("name") or "").strip() or None,
        "currency": currency,
        "price": price,
        "market_cap_b": market_cap_b,
        "ltm_revenue": revenue_b,
        "gross_margin": (gross_margin / 100.0) if gross_margin is not None else None,
        "growth": (growth / 100.0) if growth is not None else None,
        "op_margin": (op_margin / 100.0) if op_margin is not None else None,
        "shares_outstanding": (shares / 1e9) if shares else None,
        "net_debt": (net_debt / fx / 1e9) if net_debt is not None else None,
        "industry": (profile.get("industry") or "").strip() or None,
        "business": (profile.get("business") or "").strip() or None,
        "fx": fx,
        "fx_as_of": fx_as_of,
        "fx_live": fx_live,
    }


# --------------------------------------------------------------------------- #
# 公告 / 研报 / 行业经营数据
# --------------------------------------------------------------------------- #

# 公告类型（--type）：0 全部 / 1 财务 / 2 配股 / 3 增发 / 4 股权变动 / 5 重大 / 6 风险 / 7 其他
NOTICE_TYPES = {
    0: "全部", 1: "财务", 2: "配股", 3: "增发",
    4: "股权变动", 5: "重大", 6: "风险", 7: "其他",
}


def notices(code: str, limit: int = 10, notice_type: Optional[int] = None) -> list[dict]:
    """公告列表（A股/港股/美股）。返回 [{id, time, title, type}]。"""

    if not (code or "").strip():
        return []
    args = ["notice", "list", code, "--limit", str(max(1, int(limit)))]
    if notice_type is not None:
        args += ["--type", str(int(notice_type))]
    rows = _parse_table(run(args) or "")
    out: list[dict] = []
    for row in rows[: max(1, int(limit))]:
        # 美股公告的标题是英文，优先取中文标题（腾讯自选股提供）
        title = (row.get("chineseTitle") or "").strip() or (row.get("title") or "").strip()
        if not title:
            continue
        raw_title = (row.get("title") or "").strip()
        out.append({
            "id": (row.get("id") or "").strip(),
            "time": (row.get("time") or "").strip(),
            "title": title,
            "title_original": raw_title if raw_title and raw_title != title else None,
            "type": NOTICE_TYPES.get(_int(row.get("type")), "全部"),
            "url": (row.get("url") or "").strip() or None,
        })
    return out


def notice_detail(notice_id: str, max_chars: int = 8000) -> dict:
    """公告正文（沪深为纯文本；港美返回 PDF 链接）。"""

    if not (notice_id or "").strip():
        return {}
    text = run(["notice", "detail", notice_id]) or ""
    return {"id": notice_id, "text": text[:max_chars], "truncated": len(text) > max_chars}


def research(code: str, limit: int = 8) -> list[dict]:
    """个股或行业研报列表。返回 [{id, time, title, rating, category}]。"""

    if not (code or "").strip():
        return []
    rows = _parse_table(run(["report", "list", code, "--limit", str(max(1, int(limit)))]) or "")
    out: list[dict] = []
    for row in rows[: max(1, int(limit))]:
        title = (row.get("title") or "").strip()
        if not title:
            continue
        out.append({
            "id": (row.get("id") or "").strip(),
            "time": (row.get("time") or "").strip(),
            "title": title,
            "rating": (row.get("tzpj") or "").strip() or None,
            "category": (row.get("typeStr") or "").strip() or None,
        })
    return out


def industry_list() -> list[dict]:
    """支持经营数据的行业清单（共 28 个）。"""

    rows = _parse_table(run(["sector", "oper", "--list"]) or "")
    return [
        {"code": (r.get("code") or "").strip(), "name": (r.get("name") or "").strip()}
        for r in rows
        if (r.get("name") or "").strip()
    ]


def industry_oper(industry: str, date: Optional[str] = None) -> dict:
    """行业经营数据（价格/产量/销量/收入等指标的时序）。

    ``industry`` 传中文名（如 计算机）或标识（如 comp），**不是**板块代码。
    """

    if not (industry or "").strip():
        return {}
    args = ["sector", "oper", industry]
    if date:
        args += ["--date", str(date)]
    rows = _parse_table(run(args) or "")
    indicators = []
    for row in rows[:60]:
        name = (row.get("indicatorName") or "").strip()
        if not name:
            continue
        indicators.append({
            "name": name,
            "code": (row.get("indicatorCode") or "").strip(),
            "latest_date": (row.get("latestDate") or "").strip(),
            "latest_value": _num(row.get("latestValue")),
            "points": _int(row.get("dataPoints")),
        })
    return {"industry": industry, "count": len(indicators), "indicators": indicators}


def _int(value) -> Optional[int]:
    num = _num(value)
    return int(num) if num is not None else None
