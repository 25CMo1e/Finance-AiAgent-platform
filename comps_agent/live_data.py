"""Live data source: SEC EDGAR (deterministic) + web search + DeepSeek extraction.

The GAAP fundamentals come straight from SEC XBRL filings, so revenue, gross
margin, YoY growth and share count are reproducible. Market data (market cap,
EV, non-GAAP operating margin) and the private/M&A valuation anchors come from
web search plus a model that is told to return ``null`` rather than guess.
"""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor

from . import ifind, llm, tools, web, westock
from .models import (AnalysisInput, Company, PrivateBenchmark, Scenario,
                     classify_financial)
from .plan import Entity, Plan


UNIVERSE = ["SNOW", "MDB", "ESTC", "TDC", "DDOG", "NET", "PLTR"]
CORE = {"SNOW", "MDB", "ESTC", "TDC"}

NAMES = {
    "SNOW": "Snowflake",
    "MDB": "MongoDB",
    "ESTC": "Elastic",
    "TDC": "Teradata",
    "DDOG": "Datadog",
    "NET": "Cloudflare",
    "PLTR": "Palantir",
}


class WebDataSource:
    """Fetch a full comps input set from the live web."""

    def __init__(self, universe: list[str] | None = None, target: str = "SNOW") -> None:
        self.universe = [t.upper() for t in (universe or UNIVERSE)]
        self.target = target.upper()

    def load(self) -> AnalysisInput:
        funds = {}
        prices: dict[str, float | None] = {}
        for t in self.universe:
            try:
                funds[t] = tools.value("us_fundamentals", ticker=t)
            except Exception as exc:
                print(f"[live] SEC 抓取失败 {t}: {exc}")
                funds[t] = None
            try:
                prices[t] = tools.value("us_quote", ticker=t)
            except Exception as exc:
                print(f"[live] 行情抓取失败 {t}: {exc}")
                prices[t] = None

        op_margins: dict[str, float | None] = {}
        for t in self.universe:
            om: float | None = None
            try:
                release = tools.value("us_earnings_release", ticker=t)
                if release:
                    om = llm.extract_op_margin_from_text(t, release)
            except Exception as exc:
                print(f"[live] 财报稿抓取失败 {t}: {exc}")
            if om is None:
                try:
                    om = (
                        llm.extract_op_margins([t], NAMES, _registry_search)
                        .get(t, {})
                        .get("non_gaap_op_margin")
                    )
                except Exception:
                    om = None
            op_margins[t] = om

        anchors = llm.extract_anchors(self.target, _registry_search)

        companies: list[Company] = []
        for t in self.universe:
            f = funds.get(t)
            shares = (f or {}).get("shares_outstanding")
            price = prices.get(t)
            market_cap = (price * shares) if (price and shares) else None
            ev = (
                market_cap + (f or {}).get("net_debt")
                if market_cap is not None and (f or {}).get("net_debt") is not None
                else None
            )
            op_margin = op_margins.get(t)
            companies.append(
                Company(
                    ticker=t,
                    name=NAMES.get(t, t),
                    group="core" if t in CORE else "adjacent",
                    market_cap=round(market_cap, 1) if market_cap is not None else 0.0,
                    ev=round(ev, 1) if ev is not None else None,
                    ltm_revenue=(f or {}).get("ltm_revenue"),
                    gross_margin=(f or {}).get("gross_margin"),
                    growth=(f or {}).get("growth"),
                    op_margin=(op_margin / 100.0) if op_margin is not None else None,
                )
            )

        private = self._private_benchmarks(anchors)
        scenarios = self._scenarios(companies)

        target_f = funds.get(self.target) or {}
        shares = target_f.get("shares_outstanding") or 0.0
        price = prices.get(self.target) or 0.0
        mcap = (price * shares) if (price and shares) else 0.0
        net_debt = target_f.get("net_debt") or 0.0

        return AnalysisInput(
            companies=companies,
            private_benchmarks=private,
            scenarios=scenarios,
            target_ticker=self.target,
            shares_outstanding=shares,
            net_debt=net_debt,
            reference_price=price,
            as_of="SEC 最新 10-Q + 联网搜索（实时）",
        )

    def _private_benchmarks(self, anchors: dict) -> list[PrivateBenchmark]:
        out: list[PrivateBenchmark] = []
        db = anchors.get("databricks") or {}
        if db.get("valuation_b") is not None:
            out.append(
                PrivateBenchmark(
                    label="Databricks 一级市场融资",
                    business="Lakehouse（数据工程 + SQL + AI 训练/推理）",
                    value=f"投后估值约 {db['valuation_b']:g} 亿美元",
                    multiple=db.get("multiple"),
                    revenue=(
                        f"年化收入 {db['revenue_run_rate_b']:g} 亿美元"
                        if db.get("revenue_run_rate_b") is not None
                        else None
                    ),
                    growth=(
                        f"{db['growth_pct']:g}%"
                        if db.get("growth_pct") is not None
                        else None
                    ),
                )
            )
        cflt = anchors.get("confluent") or {}
        if cflt.get("deal_value_b") is not None:
            out.append(
                PrivateBenchmark(
                    label="IBM 收购 Confluent",
                    business="实时数据流（Apache Kafka 商业化）",
                    value=f"约 {cflt['deal_value_b']:g} 亿美元",
                    multiple=cflt.get("multiple"),
                    growth=(
                        f"{cflt['growth_pct']:g}%"
                        if cflt.get("growth_pct") is not None
                        else None
                    ),
                )
            )
        infa = anchors.get("informatica") or {}
        if infa.get("deal_value_b") is not None:
            out.append(
                PrivateBenchmark(
                    label="Salesforce 收购 Informatica",
                    business="数据集成、主数据管理与治理",
                    value=f"约 {infa['deal_value_b']:g} 亿美元",
                    multiple=infa.get("multiple"),
                    growth=(
                        f"{infa['growth_pct']:g}%"
                        if infa.get("growth_pct") is not None
                        else None
                    ),
                )
            )
        return out

    def _scenarios(self, companies: list[Company]) -> list[Scenario]:
        target = next((c for c in companies if c.ticker == self.target), None)
        cur = target.ev_revenue if target and target.ev_revenue else 1.0
        cur = round(cur, 1)
        return [
            Scenario(
                name="悲观 · 增速回落",
                multiple=round(cur * 0.70, 1),
                rationale="增速回落至同业中枢，估值向可比组收敛",
            ),
            Scenario(
                name="中性 · 估值维持",
                multiple=round(cur * 0.88, 1),
                rationale="增速温和回落，倍数小幅下修",
            ),
            Scenario(
                name="当前定价",
                multiple=cur,
                rationale="市场当前已定价的情景",
            ),
            Scenario(
                name="乐观 · 溢价扩张",
                multiple=round(cur * 1.25, 1),
                rationale="增长/利润率超预期，估值向私募锚靠拢",
            ),
        ]


# --------------------------------------------------------------------------- #
# Plan-driven data source (any target, any sector)
# --------------------------------------------------------------------------- #

QUALITY_SEC = "SEC XBRL + Nasdaq 行情（权威口径）"
QUALITY_WESTOCK = "腾讯自选股 westock（A股财报 TTM，人民币按 1 美元≈7.2 元折算）"
QUALITY_IFIND = "同花顺 iFinD（A股，TTM 口径）"
QUALITY_WEB = "搜索 + 模型抽取（二手口径，需核对）"
QUALITY_NONE = "未找到公开数据"


def _registry_search(query: str, max_results: int = 6) -> list[dict]:
    """搜索能力经注册表调用（因此每次调用都会写审计日志）。"""

    return tools.value("web_search", default=[], query=query, max_results=max_results) or []

_NUMERIC_PROFILE_FIELDS = (
    ("valuation_b", "估值/市值"),
    ("revenue_b", "营收"),
    ("growth_pct", "增速"),
    ("gross_margin_pct", "毛利率"),
    ("op_margin_pct", "利润率"),
)


def _profile_numbers(profile: dict) -> list[str]:
    """Which numeric fields the extraction actually managed to fill."""

    return [
        label
        for key, label in _NUMERIC_PROFILE_FIELDS
        if isinstance(profile.get(key), (int, float))
    ]


def _profile_has_revenue(profile: dict) -> bool:
    return isinstance(profile.get("revenue_b"), (int, float))


def _merge_profiles(first: dict, second: dict) -> dict:
    """A second search pass only fills blanks; queries/sources accumulate."""

    out = dict(first)
    for key, value in (second or {}).items():
        if key in ("queries", "sources"):
            continue
        if out.get(key) in (None, "", False):
            out[key] = value
    out["queries"] = list(
        dict.fromkeys((first.get("queries") or []) + (second.get("queries") or []))
    )
    sources = list(first.get("sources") or [])
    seen = {s.get("url") for s in sources}
    sources += [s for s in (second.get("sources") or []) if s.get("url") not in seen]
    out["sources"] = sources[:10]
    return out


# 行业经营数据只认这 28 个行业名；这里把计划里的赛道描述映射过去
_INDUSTRY_KEYWORDS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("半导体", "芯片", "元器件", "集成电路"), "电子"),
    (("软件", "saas", "云", "数据", "信息", "互联网", "计算机", "人工智能", "ai", "数字化"), "计算机"),
    (("通信", "5g", "光模块", "运营商"), "通信"),
    (("传媒", "游戏", "影视", "广告", "娱乐"), "传媒"),
    (("医药", "生物", "医疗", "器械", "创新药"), "医药生物"),
    (("银行",), "银行"),
    (("保险", "券商", "证券", "非银", "金融科技"), "非银金融"),
    (("白酒", "食品", "饮料", "啤酒", "调味品"), "食品饮料"),
    (("家电", "白电", "厨电"), "家用电器"),
    (("汽车", "整车", "零配件", "零部件"), "汽车"),
    (("电力设备", "新能源", "光伏", "风电", "储能", "锂电", "电池"), "电力设备"),
    (("军工", "国防"), "国防军工"),
    (("机械", "装备", "自动化", "机器人"), "机械设备"),
    (("化工", "化学品", "材料"), "基础化工"),
    (("钢铁", "特钢"), "钢铁"),
    (("煤炭", "煤化工"), "煤炭"),
    (("有色", "黄金", "铜", "铝", "锂矿"), "有色金属"),
    (("石油", "石化", "油气"), "石油石化"),
    (("电力", "公用事业", "水务", "燃气"), "公用事业"),
    (("房地产", "地产"), "房地产"),
    (("建筑", "基建", "工程"), "建筑装饰"),
    (("建材", "水泥", "玻璃"), "建筑材料"),
    (("交运", "交通运输", "物流", "航运", "机场", "港口", "快递"), "交通运输"),
    (("零售", "商贸", "电商", "超市", "渠道"), "商贸零售"),
    (("社服", "旅游", "酒店", "餐饮", "教育"), "社会服务"),
    (("纺服", "纺织", "服装"), "纺织服饰"),
    (("美容", "化妆品"), "美容护理"),
    (("农业", "农林牧渔", "养殖", "种业", "饲料"), "农林牧渔"),
    (("环保", "固废", "水处理"), "环保"),
)


def map_industry(sector: str, available: list[str] | None = None) -> str | None:
    """把计划里的赛道描述映射成 westock 认可的行业名（如「云数据仓库」→「计算机」）。"""

    text = (sector or "").lower()
    if not text:
        return None
    names = available or [item.get("name", "") for item in tools.value(
        "industry_list", default=[]) or []]
    for name in names:                       # 先看赛道描述里是否直接出现了行业名
        if name and name in (sector or ""):
            return name
    for keywords, industry in _INDUSTRY_KEYWORDS:
        if any(k in text for k in keywords):
            return industry if (not names or industry in names) else None
    return None


# Fields a target's own material can supply for its profile. First-party facts
# (the company describing itself) outrank anything the search path found.
_DOC_PROFILE_FIELDS = (
    "name", "ticker", "listed", "market", "business", "founded", "headcount",
    "valuation_b", "revenue_b", "growth_pct", "gross_margin_pct", "op_margin_pct",
    "last_round", "customers",
)


def merge_doc_profile(profile: dict, doc_target: dict) -> dict:
    """Overlay the target's own material onto a search-derived profile."""

    if not doc_target:
        return profile
    out = dict(profile or {})
    filled = False
    for key in _DOC_PROFILE_FIELDS:
        value = doc_target.get(key)
        if value not in (None, "", False):
            out[key] = value
            filled = True
    if not filled:
        return profile
    note = str(out.get("note") or "").strip()
    marker = "目标公司提供材料（一手来源）"
    if marker not in note:
        out["note"] = (note + "；" + marker).strip("；") if note else marker
    if isinstance(out.get("valuation_b"), (int, float)) or isinstance(
        out.get("revenue_b"), (int, float)
    ):
        out["confidence"] = "high（一手材料）"
    out["queries"] = out.get("queries") or []
    out["sources"] = out.get("sources") or []
    return out


class PlannedDataSource:
    """Build the analysis input for whatever the user actually asked about.

    For every entity the pipeline prefers the authoritative path (SEC XBRL
    fundamentals + Nasdaq quote). Anything that path cannot cover - non-US
    listings, private companies, unusual industries - falls back to web search
    plus model extraction, and the row is tagged with its data source so the
    report never presents二手 data as if it came from a filing.
    """

    def __init__(self, plan: Plan, log=None, search=None) -> None:
        self.plan = plan
        self.log = log or (lambda _msg: None)
        self.search = search or _registry_search

    # -- public API ------------------------------------------------------
    def load(self) -> AnalysisInput:
        entities: list[tuple[str, Entity]] = [("target", self.plan.target)] + [
            ("peer", p) for p in self.plan.peers
        ]
        # Sector anchors are independent of the per-company fetches: start them
        # first so the search/LLM latency overlaps instead of adding up.
        anchors_pool = ThreadPoolExecutor(max_workers=1)
        anchors_future = anchors_pool.submit(self._sector_anchors)

        prepared = self._prepare_all(entities)
        if not self.plan.peers:
            fresh: list[tuple[str, Entity]] = []
            for prop in self._propose_peers():
                name = str(prop.get("name") or "").strip()
                if not name:
                    continue
                ent = Entity(
                    name=name,
                    ticker=(str(prop.get("ticker") or "").strip().upper() or None),
                    listed=prop.get("listed") if isinstance(prop.get("listed"), bool) else None,
                    note=str(prop.get("note") or "").strip(),
                )
                self.plan.peers.append(ent)
                fresh.append(("peer", ent))
            prepared.extend(self._prepare_all(fresh))

        op_margins = {
            p["ent"].ticker: p["op_margin"]
            for p in prepared
            if p["ent"].ticker and p["op_margin"] is not None
        }
        companies = [
            self._company(p["kind"], p["ent"], p["sec"], p["price"], p["profile"],
                          op_margins.get(p["ent"].ticker or ""), p.get("source"),
                          p.get("quality_label"), industry=p.get("industry", ""),
                          financial_sector=p.get("financial_sector", ""))
            for p in prepared
        ]

        # 公司动态（公告 / 研报）与行业经营数据：走数据类工具，写进报告的两节
        try:
            dynamics = self._dynamics()
        except Exception as exc:  # noqa: BLE001 - 动态数据缺失不应影响主报告
            self.log(f"        公司动态/行业数据抓取失败：{type(exc).__name__}: {exc}")
            dynamics = {}

        try:
            sector_anchors = anchors_future.result()
        except Exception as exc:  # noqa: BLE001
            self.log(f"        估值锚点抽取失败：{type(exc).__name__}: {exc}")
            sector_anchors = []
        finally:
            anchors_pool.shutdown(wait=False)

        target_sec = next(
            (p["sec"] for p in prepared if p["kind"] == "target" and p["sec"]), {}
        )
        target_profile = next(
            (p["profile"] for p in prepared if p["kind"] == "target"), {}
        )

        target = companies[0]
        core = [c for c in companies if c.group == "core"]
        notes: list[str] = []
        if len(core) < 2:
            notes.append(
                "核心可比组不足 2 家（进入中位数的样本偏少），中位数参考意义有限。"
            )
        unlisted = [c for c in companies if c.group == "private"]
        if unlisted:
            notes.append("未上市 / 无倍数标的仅作为估值锚点，不进入中位数。")

        return AnalysisInput(
            companies=companies,
            private_benchmarks=self._anchors(companies, sector_anchors),
            scenarios=self._scenarios(companies, target),
            target_ticker=target.ticker,
            target_name=self.plan.target.name,
            target_listed=None if self.plan.target.ticker else False if
            target_profile.get("listed") is False else None,
            target_profile=target_profile,
            dynamics=dynamics,
            documents=self.plan.doc_insight or {},
            shares_outstanding=float(target_sec.get("shares_outstanding") or 0.0),
            net_debt=float(target_sec.get("net_debt") or 0.0),
            reference_price=float(
                next((p["price"] for p in prepared
                      if p["kind"] == "target" and p["price"]), 0.0) or 0.0
            ),
            as_of=self._as_of(companies),
            notes=" ".join(notes),
        )

    @staticmethod
    def _as_of(companies: list[Company]) -> str:
        """Say what actually produced the numbers, not what was attempted."""

        qualities = {c.data_quality for c in companies}
        sources: list[str] = []
        if any(q.startswith("SEC") for q in qualities):
            sources.append("SEC 最新 10-Q + Nasdaq 行情")
        if any("同花顺" in q for q in qualities):
            sources.append("同花顺 iFinD（A股 TTM）")
        if any("westock" in q for q in qualities):
            sources.append("腾讯自选股（A股）")
        if any("搜索" in q for q in qualities):
            sources.append("联网搜索 + 模型抽取（二手口径）")
        if not sources:
            return "未取得数据（目标不在当前数据源覆盖范围内）"
        return " + ".join(sources) + "（实时）"

    # -- fetching --------------------------------------------------------
    def _prepare_all(self, entities: list[tuple[str, Entity]]) -> list[dict]:
        """Fetch everything needed for the given entities, in parallel.

        Each company is independent, so the (network-bound) work is fanned out
        over a small pool. SEC's own fetcher stays throttled by ``web._fetch``.
        """

        if not entities:
            return []
        workers = max(1, min(4, len(entities)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            return list(pool.map(self._prepare_one, entities))

    def _prepare_one(self, item: tuple[str, Entity]) -> dict:
        kind, ent = item
        sec: dict = {}
        price = None
        profile: dict = {}
        op_margin = None
        source = None
        quality_label = None

        if ent.ticker:
            sec = self._sec(ent)
            price = self._price(ent)
            if sec:
                op_margin = self._fetch_op_margin(ent)

        if not sec:
            # A 股走「同花顺 iFinD」优先：付费权威源、TTM 口径、市值用交易日股本；
            # 同花顺不可用（没配 token / 未覆盖）时退回腾讯自选股。
            metrics = self._ifind(ent)
            chosen = "ifind" if metrics else None
            if not metrics:
                metrics = self._westock(ent)
                chosen = "westock" if metrics else None
            if metrics:
                sec = {k: metrics.get(k) for k in
                       ("shares_outstanding", "net_debt", "ltm_revenue",
                        "gross_margin", "growth", "op_margin", "pe", "pb")}
                sec["industry"] = metrics.get("industry")
                # price is quoted in local currency; the rest of the pipeline is
                # USD, and market cap is derived as price x shares.
                price = (metrics["price"] / metrics["fx"]) if metrics.get("price") else None
                op_margin = (metrics["op_margin"] * 100.0
                             if metrics.get("op_margin") is not None else None)
                source = chosen
                quality_label = (ifind.quality_label(metrics) if chosen == "ifind"
                                 else westock.quality_label(metrics))

        if not sec:
            # Non-US listing, private company, or an issuer whose XBRL does not
            # expose the standard tags: fall back to search + model extraction.
            profile = self._profile(ent)
            if profile and not ent.note:
                ent.note = str(profile.get("business") or "").strip()[:40]
            if not _profile_has_revenue(profile) and llm.available():
                # Revenue is what multiples need; if it is still missing, widen
                # the search before giving up so a thin company yields whatever
                # the web actually knows (valuation, funding, qualitative facts).
                deeper = self._profile(ent, deep=True)
                profile = _merge_profiles(profile, deeper) if profile else deeper
        if kind == "target":
            profile = merge_doc_profile(profile, (self.plan.doc_insight or {}).get("target") or {})

        # 金融业分类：行业标签优先，缺失时才退回公司名（见 models.classify_financial）。
        # 分类只是贴标记，不改任何财务字段——被排除的只是 EV 倍数统计。
        industry = str(sec.get("industry") or profile.get("industry") or "").strip()
        financial_sector = classify_financial(
            industry, name=ent.name, business=str(profile.get("business") or ""))
        if financial_sector:
            self.log(f"        {ent.name}: 识别为金融业（{financial_sector}，行业标签「{industry or '无'}」）"
                     f"——EV 倍数不参与中位数统计")

        return {"kind": kind, "ent": ent, "sec": sec, "price": price,
                "profile": profile, "op_margin": op_margin, "source": source,
                "quality_label": quality_label, "industry": industry,
                "financial_sector": financial_sector}

    def _target_code(self) -> str | None:
        """目标公司在腾讯自选股里的代码（sz002230 / hk02495 / usSNOW）。"""

        ticker = (self.plan.target.ticker or "").strip()
        if re.match(r"^(sh|sz|bj)\d{6}$", ticker, re.I):
            return ticker.lower()
        if re.match(r"^hk\d{4,5}$", ticker, re.I):
            return ticker.lower()
        if re.match(r"^[A-Za-z]{1,5}$", ticker):
            return "us" + ticker.upper()
        return tools.value("cn_search", name=self.plan.target.name)

    def _dynamics(self) -> dict:
        """公司动态（近期公告 + 研报）与行业经营数据，供报告对应两节使用。"""

        out: dict = {}
        code = self._target_code()
        if code:
            notices = tools.value("cn_notices", default=[], code=code, limit=6) or []
            research = tools.value("cn_research", default=[], code=code, limit=5) or []
            if notices or research:
                out.update({"code": code, "notices": notices, "research": research})
                self.log(f"        公司动态（{code}）：公告 {len(notices)} 条 / 研报 {len(research)} 篇")
            else:
                self.log(f"        公司动态：{code} 未取到公告与研报")
        industry = map_industry(self.plan.sector)
        if industry:
            data = tools.value("industry_oper", default={}, industry=industry) or {}
            if data.get("indicators"):
                out["industry"] = data
                out["industry_name"] = industry
                out["industry_mapped_from"] = self.plan.sector
                self.log(f"        行业经营数据：{industry}（映射自「{self.plan.sector}」）"
                         f"共 {data.get('count')} 个指标")
        return out

    def _westock(self, ent: Entity) -> dict | None:
        """Fundamentals from Tencent 自选股, resolved by company name."""

        if not westock.available():
            return None
        try:
            code = self._a_share_code(ent)
            if not code:
                return None
            data = tools.value("cn_fundamentals", code=code)
        except Exception as exc:  # noqa: BLE001
            self.log(f"        {ent.name}: westock 查询失败 {type(exc).__name__}: {exc}")
            return None
        if not data or not data.get("ltm_revenue"):
            return None
        self.log(
            f"        {ent.name}: westock 命中 {code}｜营收 {data['ltm_revenue']:.2f}$B"
            f"｜毛利率 {data['gross_margin']:.1%}"
        )
        return data

    def _a_share_code(self, ent: Entity) -> str | None:
        """公司名 / 代码 -> 带市场前缀的 A 股代码（如 ``sz002230``）。

        港股、美股返回 None——这些标的的两条 A 股链路都不覆盖，交给搜索路径。
        """

        ticker = (ent.ticker or "").strip()
        if re.match(r"^(sh|sz|bj)\d{6}$", ticker, re.I):
            return ticker.lower()
        if not ent.name:
            return None
        code = tools.value("cn_search", name=ent.name)
        if code and code[:2].lower() in ("sh", "sz", "bj"):
            return code.lower()
        return None

    def _ifind(self, ent: Entity) -> dict | None:
        """A 股基本面走同花顺 iFinD（权威口径），返回与 ``_westock`` 同构的字典。

        口径要点：收入/毛利/营业利润用 **TTM**（12 个月），货币资金/净债务用
        **最新报告期时点值**，市值用 **交易日收盘价 × 交易日总股本**。换算成美元十亿
        后才能和美股那几张表放在一起，所以这里同时带上实时汇率。
        """

        if not ifind.available():
            return None
        code = self._a_share_code(ent)
        if not code:
            return None
        try:
            rows = tools.value("ifind_fundamentals", default=[],
                               codes=ifind.to_ths(code)) or []
        except Exception as exc:  # noqa: BLE001
            self.log(f"        {ent.name}: 同花顺查询失败 {type(exc).__name__}: {exc}")
            return None
        if not rows or not (rows[0].get("ttm") or {}).get("ths_revenue_stock"):
            return None

        row = rows[0]
        fx = tools.value("fx_rate", default={}, currency="CNY") or {}
        rate = fx.get("rate") or 7.2
        data = ifind.to_metrics(row, fx=rate, fx_as_of=str(fx.get("as_of") or ""),
                                fx_live=bool(fx.get("live")))
        # 金融业分类要有行业依据：同花顺这套指标里没有行业字段，借 westock 的 profile
        # （一次轻量调用，只在装了 westock 时可用）。拿不到就留空——分类退回公司名关键字，
        # 绝不会因为拿不到标签就把一家金融企业当成工商企业照算 EV 倍数。
        if westock.available():
            try:
                data["industry"] = westock.industry(code) or ""
            except Exception as exc:  # noqa: BLE001 - 分类辅助，失败不影响取数
                self.log(f"        {ent.name}: 行业标签获取失败 {type(exc).__name__}")
        margin = (f"｜毛利率 {data['gross_margin']:.1%}"
                  if data.get("gross_margin") is not None else "")
        self.log(
            f"        {ent.name}: 同花顺命中 {row.get('thscode')}"
            f"｜TTM 营收 {data['ltm_revenue']:.2f}$B{margin}"
            f"｜报告期 {row.get('period')}"
        )
        return data

    def _sec(self, ent: Entity) -> dict:
        try:
            data = tools.value("us_fundamentals", default={}, ticker=ent.ticker) or {}
        except Exception as exc:  # noqa: BLE001
            self.log(f"        SEC 抓取失败 {ent.ticker}：{type(exc).__name__}: {exc}")
            return {}
        if data:
            self.log(f"        {ent.ticker}: SEC 已取得 LTM 营收 / 毛利率 / 增速")
        else:
            self.log(f"        {ent.ticker}: SEC 无可用季度数据（非 10-Q 申报或非常规口径），改走搜索")
        return data

    def _price(self, ent: Entity) -> float | None:
        try:
            return tools.value("us_quote", ticker=ent.ticker)
        except Exception as exc:  # noqa: BLE001
            self.log(f"        行情抓取失败 {ent.ticker}：{type(exc).__name__}: {exc}")
            return None

    def _profile(self, ent: Entity, deep: bool = False) -> dict:
        if not llm.available():
            self.log(f"        {ent.name}: 无 SEC 覆盖，且未配置 API key，无法联网抽取")
            return {}
        label = "加宽检索" if deep else "搜索 + 模型抽取"
        self.log(f"        {ent.name}: 无 SEC 覆盖，改用{label}…")
        try:
            data = llm.extract_company_profile(
                ent.name, self.search, sector=self.plan.sector, deep=deep, ticker=ent.ticker,
            ) or {}
        except Exception as exc:  # noqa: BLE001
            self.log(f"        {ent.name}: 抽取失败 {type(exc).__name__}: {exc}")
            return {}
        if data:
            found = _profile_numbers(data)
            self.log(
                f"        {ent.name}: 抽取完成，命中 "
                + ("、".join(found) if found else "定性信息（无财务数字）")
                + f"；来源 {len(data.get('sources') or [])} 条"
            )
        return data

    def _fetch_op_margin(self, ent: Entity) -> float | None:
        """Latest-quarter Non-GAAP operating margin (percent).

        Preferred source is the company's own 8-K earnings exhibit (EX-99.1),
        which is what the company itself discloses. Search + model is only a
        fallback, because that path is second-hand.
        """

        if not llm.available():
            return None
        try:
            release = tools.value("us_earnings_release", ticker=ent.ticker)
            if release:
                value = llm.extract_op_margin_from_text(ent.ticker, release)
                if value is not None:
                    return float(value)
        except Exception as exc:  # noqa: BLE001
            self.log(f"        8-K 财报稿抓取失败 {ent.ticker}：{type(exc).__name__}: {exc}")
        try:
            data = llm.extract_op_margins([ent.ticker], {ent.ticker: ent.name}, self.search)
            value = (data.get(ent.ticker) or {}).get("non_gaap_op_margin")
            return float(value) if value is not None else None
        except Exception:
            return None

    def _propose_peers(self) -> list[dict]:
        if not llm.available():
            self.log("        未配置 API key，无法自动推荐可比公司（请在需求里写明可比公司）。")
            return []
        self.log("        需求未给出可比公司，联网推荐同业…")
        try:
            return llm.extract_peers(self.plan.target.name, self.plan.sector, self.search)
        except Exception as exc:  # noqa: BLE001
            self.log(f"        同业推荐失败：{type(exc).__name__}: {exc}")
            return []

    # -- assembly --------------------------------------------------------
    def _company(self, kind: str, ent: Entity, sec: dict, price, profile: dict,
                 op_margin_pct: float | None = None, source: str | None = None,
                 quality_label: str | None = None, industry: str = "",
                 financial_sector: str = "") -> Company:
        ticker = ent.ticker or ent.name
        name = ent.name or ticker
        listed = ent.listed
        listed = listed if listed is not None else (bool(sec) or None)

        shares = sec.get("shares_outstanding")
        market_cap = (price * shares) if (price and shares) else None
        net_debt = sec.get("net_debt")
        ev = (market_cap + net_debt) if (market_cap is not None and net_debt is not None) else None
        quality = QUALITY_SEC if sec else None
        if source in ("westock", "ifind") and sec:
            default = QUALITY_IFIND if source == "ifind" else QUALITY_WESTOCK
            quality = quality_label or default
        notes = ent.note

        if not sec and profile:
            valuation = profile.get("valuation_b")
            market_cap = float(valuation) if isinstance(valuation, (int, float)) else market_cap
            if market_cap is not None and ev is None:
                ev = market_cap  # 无净债务数据时用投后估值近似 EV
                notes = (notes + " EV 用最新估值/市值近似").strip()
            quality = QUALITY_WEB
            if profile.get("listed") is False:
                listed = False
            for key in ("business", "last_round"):
                text = str(profile.get(key) or "").strip()
                if text and text not in notes:
                    notes = (notes + " " + text).strip()

        def pct(key):
            v = profile.get(key)
            return (float(v) / 100.0) if isinstance(v, (int, float)) else None

        ltm_revenue = sec.get("ltm_revenue")
        if ltm_revenue is None:
            v = profile.get("revenue_b")
            ltm_revenue = float(v) if isinstance(v, (int, float)) else None

        gross_margin = sec.get("gross_margin")
        if gross_margin is None:
            gross_margin = pct("gross_margin_pct")
        growth = sec.get("growth")
        if growth is None:
            growth = pct("growth_pct")
        # op_margin_pct 是百分数（如 15.3 表示 15.3%），内部统一用小数。
        op_margin = (op_margin_pct / 100.0) if op_margin_pct is not None else sec.get("op_margin")
        if op_margin is None:
            op_margin = pct("op_margin_pct")

        if quality is None:
            quality = QUALITY_NONE
            notes = (notes + " 未找到可用数据").strip()

        if kind == "target":
            group = "core"
        elif listed is False or (ev is None and market_cap is None):
            group = "private"
        elif not sec:
            group = "adjacent"
        else:
            group = "core"

        return Company(
            ticker=ticker,
            name=name,
            group=group,
            market_cap=market_cap,
            ev=ev,
            ltm_revenue=ltm_revenue,
            gross_margin=gross_margin,
            growth=growth,
            op_margin=op_margin,
            notes=notes,
            data_quality=quality,
            industry=industry or str(sec.get("industry") or ""),
            financial_sector=financial_sector,
            ev_multiple_applicable=not financial_sector,
            ev_exclusion_reason=("" if not financial_sector else
                                 f"金融业（{financial_sector}）：EV 含客户资金/回购等同业负债，"
                                 "与工商企业不可比，不参与 EV 倍数中位数统计"),
            pe=sec.get("pe"),
            pb=sec.get("pb"),
        )

    def _anchors(self, companies: list[Company],
                 sector_anchors: list[dict] | None = None) -> list[PrivateBenchmark]:
        out: list[PrivateBenchmark] = []
        for c in companies:
            if c.group != "private" or c is companies[0]:
                continue
            value = (
                f"估值/市值约 {c.market_cap:.1f} 十亿美元"
                if c.market_cap
                else "估值不明确"
            )
            out.append(
                PrivateBenchmark(
                    label=c.name,
                    business=c.notes or "同赛道可比标的",
                    value=value,
                    multiple=c.ev_revenue,
                    revenue=(f"收入约 {c.ltm_revenue:.1f} 十亿美元" if c.ltm_revenue else None),
                    growth=(f"{c.growth * 100:.0f}%" if c.growth is not None else None),
                )
            )
        for item in (sector_anchors or []):
            label = str(item.get("label") or "").strip()
            if not label:
                continue
            multiple = item.get("multiple")
            out.append(
                PrivateBenchmark(
                    label=label,
                    business=str(item.get("business") or ""),
                    value=str(item.get("value") or ""),
                    multiple=float(multiple) if isinstance(multiple, (int, float)) else None,
                    revenue=str(item.get("revenue") or "") or None,
                    growth=str(item.get("growth") or "") or None,
                    deal=str(item.get("deal") or ""),
                )
            )
        return out

    def _sector_anchors(self) -> list[dict]:
        if not llm.available():
            return []
        try:
            return llm.extract_sector_anchors(self.plan.target.name, self.plan.sector, self.search)
        except Exception as exc:  # noqa: BLE001
            self.log(f"        估值锚点抽取失败：{type(exc).__name__}: {exc}")
            return []

    def _scenarios(self, companies: list[Company], target: Company) -> list[Scenario]:
        base = target.ev_revenue
        if base is None:
            peers = [c for c in companies if c is not target and c.ev_revenue is not None]
            if peers:
                peers.sort(key=lambda c: c.ev_revenue)
                base = peers[len(peers) // 2].ev_revenue
        if base is None:
            return []
        base = round(base, 1)
        return [
            Scenario(name="悲观 · 倍数向同业下沿收敛", multiple=round(base * 0.7, 1),
                     rationale="增长放缓或利润率不及预期，估值向可比组下沿回归"),
            Scenario(name="中性 · 估值小幅下修", multiple=round(base * 0.85, 1),
                     rationale="基本面符合预期，倍数向可比组中位数靠拢"),
            Scenario(name="当前定价", multiple=base,
                     rationale="市场当前已定价的倍数（目标公司 EV/营收 或同业中位数）"),
            Scenario(name="乐观 · 溢价扩张", multiple=round(base * 1.25, 1),
                     rationale="增长/利润率超预期，享受高于同业的稀缺性溢价"),
        ]
