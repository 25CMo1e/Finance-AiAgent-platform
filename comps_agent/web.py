"""Web data-fetching utilities (no third-party dependencies).

Two capabilities are provided:
  1. SEC EDGAR fundamentals (authoritative GAAP data, key-free).
  2. DuckDuckGo HTML search (for market/news data that lives outside filings).

Network calls are cached under ``.cache/`` so repeated runs stay fast and
auditable. Every function raises ``RuntimeError`` on network failure so callers
can degrade gracefully.
"""

from __future__ import annotations

import html
import hashlib
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


CACHE_DIR = Path(".cache")

REVENUE_TAGS = [
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "RevenueFromContractWithCustomerIncludingAssessedTax",
    "Revenues",
    "SalesRevenueNet",
    "RevenuesNetOfInterestExpense",
]

COST_TAGS = [
    "CostOfGoodsAndServicesSold",
    "CostOfRevenue",
    "CostOfGoodsSold",
    "CostOfServices",
]

SHARE_TAGS = [
    "EntityCommonStockSharesOutstanding",
]

SHARE_FALLBACK_TAGS = [
    "WeightedAverageNumberOfDilutedSharesOutstanding",
    "WeightedAverageNumberOfSharesOutstandingBasic",
    "CommonStockSharesOutstanding",
]

CASH_TAGS = [
    "CashAndCashEquivalentsAtCarryingValue",
    "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents",
]

ST_INVESTMENT_TAGS = [
    "ShortTermInvestments",
    "AvailableForSaleSecuritiesDebtSecuritiesCurrent",
]

DEBT_TAGS = [
    "LongTermDebtNoncurrent",
    "LongTermDebt",
    "LongTermDebtCurrent",
    "DebtCurrent",
    "ConvertibleNotesPayableNoncurrent",
    "ConvertibleNotesPayableCurrent",
    "ConvertibleDebtNoncurrent",
    "ConvertibleDebtCurrent",
]


def _ua_json() -> dict:
    return {
        "User-Agent": "codex-comps-agent contact@example.com",
        "Accept": "application/json",
    }


def _ua_html() -> dict:
    return {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml",
    }


_last_call = 0.0


def _fetch(url: str, headers: dict) -> bytes:
    global _last_call
    # Gentle throttle to stay within SEC's fair-access guidance.
    elapsed = time.time() - _last_call
    if elapsed < 0.12:
        time.sleep(0.12 - elapsed)

    last_exc: Exception | None = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=40) as resp:
                _last_call = time.time()
                return resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code in (429, 500, 502, 503, 504) and attempt < 2:
                time.sleep(1.5 * (attempt + 1))
                last_exc = exc
                continue
            raise
        except urllib.error.URLError as exc:
            if attempt < 4:
                time.sleep(2.0 * (attempt + 1))
                last_exc = exc
                continue
            raise
    raise last_exc  # type: ignore[misc]


def http_json(url: str, cache_key: str | None = None) -> dict:
    if cache_key:
        p = CACHE_DIR / cache_key
        if p.exists():
            return json.loads(p.read_text(encoding="utf-8"))
    data = json.loads(_fetch(url, _ua_json()).decode("utf-8"))
    if cache_key:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        (CACHE_DIR / cache_key).write_text(json.dumps(data), encoding="utf-8")
    return data


def http_text(
    url: str,
    cache_key: str | None = None,
    headers: dict | None = None,
) -> str:
    if cache_key:
        p = CACHE_DIR / cache_key
        if p.exists():
            return p.read_text(encoding="utf-8")
    text = _fetch(url, headers or _ua_html()).decode("utf-8", "ignore")
    if cache_key:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        (CACHE_DIR / cache_key).write_text(text, encoding="utf-8")
    return text


# --------------------------------------------------------------------------- #
# SEC EDGAR
# --------------------------------------------------------------------------- #

_ticker_map: dict[str, str] | None = None
_name_index: dict[str, str] | None = None

_NAME_NOISE = re.compile(
    r"\b(inc|incorporated|corp|corporation|co|company|ltd|limited|plc|llc|holdings?|"
    r"group|technologies|technology|systems|international|sa|nv|ag|class|common|stock|the)\b"
)


def _normalise_name(name: str) -> str:
    s = name.lower().replace("&", " and ")
    s = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", " ", s)
    s = _NAME_NOISE.sub(" ", s)
    return re.sub(r"\s+", " ", s).strip()


def cik_for(ticker: str) -> str | None:
    global _ticker_map
    if _ticker_map is None:
        data = http_json(
            "https://www.sec.gov/files/company_tickers.json",
            cache_key="company_tickers.json",
        )
        _ticker_map = {
            item["ticker"].upper(): str(item["cik_str"]).zfill(10)
            for item in data.values()
        }
    return _ticker_map.get(ticker.upper())


def ticker_for_name(name: str) -> str | None:
    """Best-effort company name -> US ticker lookup via the SEC registrant list.

    Only resolves names of SEC registrants (i.e. US-listed issuers); anything
    else returns ``None`` so callers can fall back to web search.
    """

    global _name_index
    if _name_index is None:
        try:
            data = http_json(
                "https://www.sec.gov/files/company_tickers.json",
                cache_key="company_tickers.json",
            )
        except Exception:  # network/permission problems must not be fatal
            return None
        idx: dict[str, str] = {}
        for item in data.values():
            title = _normalise_name(str(item.get("title", "")))
            if title:
                idx.setdefault(title, str(item["ticker"]).upper())
        _name_index = idx

    key = _normalise_name(name)
    if len(key) < 2:
        return None
    if key in _name_index:
        return _name_index[key]
    for title, ticker in _name_index.items():
        if len(key) >= 4 and (key in title or title in key):
            return ticker
    return None


def _concept(cik: str, namespace: str, tag: str) -> dict | None:
    url = (
        "https://data.sec.gov/api/xbrl/companyconcept/"
        f"CIK{cik}/{namespace}/{tag}.json"
    )
    try:
        return http_json(url, cache_key=f"{cik}_{namespace}_{tag}.json")
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise


def _first_concept(cik: str, namespace: str, tags: list[str]) -> dict | None:
    for tag in tags:
        d = _concept(cik, namespace, tag)
        if d and d.get("units"):
            return d
    return None


def _quarterly(d: dict) -> list[tuple[str, float]]:
    """Return sorted, deduplicated (end-date, value) quarterly 10-Q points."""

    out: list[tuple[str, float]] = []
    seen: set[tuple[str, float]] = set()
    for entries in d.get("units", {}).values():
        for e in entries:
            frame = e.get("frame") or ""
            if e.get("form") != "10-Q" or "Q" not in frame:
                continue
            key = (e.get("end"), e.get("val"))
            if key in seen:
                continue
            seen.add(key)
            out.append((e["end"], float(e["val"])))
    out.sort()
    return out


def _latest(d: dict) -> float | None:
    q = _quarterly(d)
    return q[-1][1] if q else None


def _latest_any(d: dict) -> float | None:
    """Latest value regardless of form (for instant items like shares/cash)."""

    best: tuple[str, float] | None = None
    for entries in d.get("units", {}).values():
        for e in entries:
            end = e.get("end") or ""
            if not end:
                continue
            if best is None or end > best[0]:
                best = (end, float(e["val"]))
    return best[1] if best else None


def sec_fundamentals(ticker: str) -> dict | None:
    """Deterministic GAAP fundamentals for one ticker from SEC XBRL."""

    cik = cik_for(ticker)
    if not cik:
        return None

    rev_d = _first_concept(cik, "us-gaap", REVENUE_TAGS)
    cost_d = _first_concept(cik, "us-gaap", COST_TAGS)
    try:
        shares_d = _first_concept(cik, "dei", SHARE_TAGS)
    except urllib.error.URLError:
        shares_d = None
    if not shares_d:
        try:
            shares_d = _first_concept(cik, "us-gaap", SHARE_FALLBACK_TAGS)
        except urllib.error.URLError:
            shares_d = None
    try:
        cash_d = _first_concept(cik, "us-gaap", CASH_TAGS)
    except urllib.error.URLError:
        cash_d = None
    try:
        sti_d = _first_concept(cik, "us-gaap", ST_INVESTMENT_TAGS)
    except urllib.error.URLError:
        sti_d = None

    rev_q = _quarterly(rev_d) if rev_d else []
    cost_q = _quarterly(cost_d) if cost_d else []
    shares = _latest_any(shares_d) if shares_d else None
    cash = _latest_any(cash_d) if cash_d else None
    st_investments = _latest_any(sti_d) if sti_d else None

    debt = None
    try:
        total_debt_tag = _concept(cik, "us-gaap", "LongTermDebt")
        if total_debt_tag and _latest_any(total_debt_tag) is not None:
            debt = _latest_any(total_debt_tag)
        else:
            debt_parts = []
            for tag in DEBT_TAGS:
                d = _concept(cik, "us-gaap", tag)
                v = _latest_any(d) if d else None
                if v:
                    debt_parts.append(v)
            debt = sum(debt_parts) if debt_parts else None
    except urllib.error.URLError:
        debt = None

    net_debt = None
    if debt is not None and cash is not None:
        net_debt = debt - cash - (st_investments or 0.0)

    if not rev_q:
        return None

    ltm_rev = sum(v for _, v in rev_q[-4:])

    # Latest single-quarter YoY growth.
    latest_end, latest_val = rev_q[-1]
    prior_year = [
        v for end, v in rev_q
        if end[:4] == str(int(latest_end[:4]) - 1) and end[5:7] == latest_end[5:7]
    ]
    growth = (latest_val / prior_year[0] - 1.0) if prior_year else None

    # GAAP gross margin (LTM).
    ltm_cost = sum(v for _, v in cost_q[-4:]) if cost_q else None
    gross_margin = (
        (1.0 - ltm_cost / ltm_rev) if (ltm_cost is not None and ltm_rev) else None
    )

    return {
        "ticker": ticker.upper(),
        "cik": cik,
        "ltm_revenue": ltm_rev / 1e9,
        "ltm_revenue_raw": ltm_rev,
        "latest_quarter_end": latest_end,
        "latest_quarter_revenue": latest_val,
        "growth": growth,
        "gross_margin": gross_margin,
        "shares_outstanding": (shares / 1e9) if shares else None,
        "cash": (cash / 1e9) if cash else None,
        "st_investments": (st_investments / 1e9) if st_investments else None,
        "total_debt": (debt / 1e9) if debt else None,
        "net_debt": (net_debt / 1e9) if net_debt is not None else None,
    }


def nasdaq_price(ticker: str) -> float | None:
    """Latest trade price from Nasdaq's free public quote endpoint."""

    url = (
        "https://api.nasdaq.com/api/quote/"
        f"{ticker.upper()}/info?assetclass=stocks"
    )
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
            "Accept": "application/json,text/plain,*/*",
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    raw = data["data"]["primaryData"].get("lastSalePrice")
    if not raw:
        return None
    try:
        return float(str(raw).replace("$", "").replace(",", ""))
    except (TypeError, ValueError):
        return None


def _html_to_text(html: str) -> str:
    """Strip tags/entities and collapse whitespace for LLM ingestion."""

    text = re.sub(r"<script.*?</script>", " ", html, flags=re.S | re.I)
    text = re.sub(r"<style.*?</style>", " ", text, flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"&nbsp;|&#160;", " ", text)
    text = re.sub(r"&amp;", "&", text)
    text = re.sub(r"&[a-z]+;", " ", text, flags=re.I)
    return re.sub(r"\s+", " ", text).strip()


def sec_latest_earnings_text(ticker: str) -> str | None:
    """Return the text of the most recent 8-K earnings press release (EX-99.1).

    This is the canonical free source for Non-GAAP metrics disclosed by the
    company itself. Returns ``None`` when no suitable exhibit can be located.
    """

    cik = cik_for(ticker)
    if not cik:
        return None
    sub = http_json(
        f"https://data.sec.gov/submissions/CIK{cik}.json",
        cache_key=f"submissions_{cik}.json",
    )
    recent = sub["filings"]["recent"]
    cik_int = int(cik)

    items = recent.get("items", [None] * len(recent["form"]))
    ordered_indices = []
    for i, form in enumerate(recent.get("form", [])):
        if form != "8-K":
            continue
        if "2.02" in (items[i] or []):
            ordered_indices.insert(0, i)  # earnings 8-Ks first
        else:
            ordered_indices.append(i)

    for i in ordered_indices:
        accession = recent["accessionNumber"][i]
        acc = accession.replace("-", "")
        idx_url = (
            f"https://www.sec.gov/Archives/edgar/data/{cik_int}/{acc}/index.json"
        )
        try:
            idx = http_json(idx_url, cache_key=f"idx_{cik}_{acc}.json")
        except urllib.error.HTTPError:
            continue
        for item in idx.get("directory", {}).get("item", []):
            name = item.get("name", "")
            if not name.lower().endswith(".htm") and not name.lower().endswith(".html"):
                continue
            low = name.lower()
            skip_words = (
                "launch",
                "pricing",
                "indenture",
                "confirmat",
                "xbrl",
                "formof",
            )
            if any(w in low for w in skip_words):
                continue
            if (
                "ex99" in low
                or "ex-99" in low
                or "press" in low
                or "earnings" in low
                or "results" in low
            ):
                doc_url = (
                    f"https://www.sec.gov/Archives/edgar/data/{cik_int}/{acc}/{name}"
                )
                try:
                    return _html_to_text(
                        http_text(
                            doc_url,
                            cache_key=f"ex_{cik}_{acc}_{name}",
                            headers=_ua_json(),
                        )
                    )
                except urllib.error.HTTPError:
                    continue
    return None


# --------------------------------------------------------------------------- #
# DuckDuckGo search
# --------------------------------------------------------------------------- #

_DDG_RESULT = re.compile(
    r'<a[^>]+class="result__a"[^>]+href="([^"]+)"[^>]*>(.*?)</a>'
)
_DDG_SNIPPET = re.compile(
    r'<a[^>]+class="result__snippet"[^>]*>(.*?)</a>'
)


def _clean_url(url: str) -> str:
    """Turn DuckDuckGo redirect links into the real destination URL."""

    url = html.unescape(url or "").strip()
    if url.startswith("//"):
        url = "https:" + url
    if "duckduckgo.com/l/" in url:
        params = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        target = params.get("uddg")
        if target and target[0]:
            return urllib.parse.unquote(target[0])
    return url


def search(query: str, max_results: int = 6) -> list[dict]:
    """DuckDuckGo HTML search. Returns [{title, url, snippet}]."""

    url = "https://html.duckduckgo.com/html/?" + urllib.parse.urlencode(
        {"q": query}
    )
    # Hash the query: slugifying would strip non-ASCII text and make every
    # Chinese query share one cache file (returning the wrong cached page).
    key = "search_" + hashlib.sha1(query.strip().lower().encode("utf-8")).hexdigest()[:16] + ".html"
    html = http_text(url, cache_key=key)

    matches = _DDG_RESULT.findall(html)  # [(url, title), ...]
    matches = matches[1:]  # first link is the echoed query, drop it
    titles = [re.sub(r"<[^>]+>", "", t).strip() for _, t in matches]
    urls = [_clean_url(u) for u, _ in matches]
    snippets = [re.sub(r"<[^>]+>", "", s).strip() for s in _DDG_SNIPPET.findall(html)]

    results = []
    for i in range(min(max_results, len(titles))):
        results.append(
            {
                "title": titles[i],
                "url": urls[i],
                "snippet": snippets[i] if i < len(snippets) else "",
            }
        )
    return results


def search_snippets(query: str, max_results: int = 6) -> str:
    rows = search(query, max_results)
    return "\n".join(
        f"- {r['title']} :: {r['snippet']} ({r['url']})" for r in rows
    )
