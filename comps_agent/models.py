"""Data models for the comps agent."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


# --- 金融业识别 ---------------------------------------------------------------
#
# 为什么要把金融业单独标出来：银行/券商/保险的资产负债表和工商企业不可比——
# 它们的"负债"里混着客户存款、客户保证金、回购与同业拆借，现金里也有大量客户资金。
# 于是 "EV = 市值 + 债务 − 现金" 这个式子对它们没有业务含义，EV/Revenue、EV/EBITDA
# 算出来的数不能横向比。项目里中信证券就是活例子：EV/Revenue 8.4x 看着便宜，
# 其实只是口径不适用。
#
# 标签直接复用项目已有的行业命名（westock 的 28 个行业 / live_data._INDUSTRY_KEYWORDS），
# 不新造一套分类法。
FINANCIAL_INDUSTRIES = ("银行", "非银金融")

# 子行业：只有在有依据时才给，否则统一落回 UNCLASSIFIED_FINANCIAL。
_SUB_SECTOR_KEYWORDS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("银行",), "银行"),
    (("证券", "券商"), "券商"),
    (("保险", "人寿", "财险", "再保险"), "保险"),
    (("信托",), "信托"),
    (("期货",), "期货"),
)

UNCLASSIFIED_FINANCIAL = "金融（子行业未细化）"


def _sub_sector(name: str, business: str) -> str:
    """从公司名、再退一步从业务描述里找子行业；找不到返回空串。"""

    for keywords, label in _SUB_SECTOR_KEYWORDS:
        if any(k in (name or "") for k in keywords):
            return label
    for keywords, label in _SUB_SECTOR_KEYWORDS:
        if any(k in (business or "") for k in keywords):
            return label
    return ""


def classify_financial(industry: str = "", name: str = "",
                       business: str = "") -> str:
    """是否金融企业，并尽量给出子行业。非金融返回空串。

    **行业标签优先于关键词**：源数据给了行业（如 westock 的 28 个行业标签），就以它
    为准，绝不用名称/业务里的字眼去推翻它——否则「财富趋势」（做证券行情交易软件，
    行业=计算机）会因为业务描述里有"证券"被误判成券商。

    只有在行业标签**完全缺失**时，才退回公司名关键字（"XX银行/XX证券/XX保险"这类
    命名是可靠信号）；且此时只用名称，不用业务描述，避免把"服务券商的软件公司"卷进来。
    """

    text = (industry or "").strip()
    if text:
        if text not in FINANCIAL_INDUSTRIES:
            return ""                       # 有可靠的行业标签且不是金融 → 明确不是
        if text == "银行":
            return "银行"                   # 标签本身就足够具体，不用再猜
        return _sub_sector(name, business) or UNCLASSIFIED_FINANCIAL

    return _sub_sector(name, "") or ""


@dataclass
class Company:
    """One comparable company.

    Monetary values are in billions of US dollars. Ratios are fractions of 1
    (e.g. 0.67 for 67%). ``growth`` and ``op_margin`` are the latest single
    quarter revenue growth and Non-GAAP operating margin respectively.
    """

    ticker: str
    name: str
    group: str  # "core", "adjacent", "private"
    market_cap: Optional[float] = None  # $B (None when genuinely unknown)
    ev: Optional[float] = None  # $B
    ltm_revenue: Optional[float] = None  # $B
    gross_margin: Optional[float] = None  # fraction, GAAP LTM
    growth: Optional[float] = None  # latest quarter YoY, fraction
    op_margin: Optional[float] = None  # latest quarter Non-GAAP, fraction
    est_gross_margin: bool = False  # LTM GM estimated from quarterly
    notes: str = ""
    data_quality: str = ""  # where the numbers came from, e.g. "SEC 10-Q + 行情"
    industry: str = ""  # 数据源给的行业标签（如 计算机 / 非银金融）
    financial_sector: str = ""  # 非空 = 金融企业，值为子行业分类
    # EV 倍数（EV/Revenue、EV/EBITDA 等）是否适用于这家公司。
    # 金融企业为 False：数字可以照算并展示（审计用），但不进中位数统计。
    ev_multiple_applicable: bool = True
    ev_exclusion_reason: str = ""
    pe: Optional[float] = None  # 市盈率（只有部分数据源提供）
    pb: Optional[float] = None  # 市净率（只有部分数据源提供）

    @property
    def ev_revenue(self) -> Optional[float]:
        if self.ev is None or not self.ltm_revenue:
            return None
        return self.ev / self.ltm_revenue

    @property
    def ev_gross_profit(self) -> Optional[float]:
        if self.ev is None or not self.ltm_revenue or self.gross_margin is None:
            return None
        return self.ev / (self.ltm_revenue * self.gross_margin)

    @property
    def rule_of_40(self) -> Optional[float]:
        if self.growth is None or self.op_margin is None:
            return None
        return (self.growth + self.op_margin) * 100.0

    @property
    def growth_adjusted(self) -> Optional[float]:
        if not self.growth or self.ev_revenue is None:
            return None
        return self.ev_revenue / (self.growth * 100.0)


@dataclass
class PrivateBenchmark:
    """A private-market / transaction valuation anchor."""

    label: str
    business: str
    value: str  # human readable value description
    multiple: Optional[float] = None  # EV / revenue multiple
    revenue: Optional[str] = None
    growth: Optional[str] = None
    deal: str = ""


@dataclass
class Scenario:
    name: str
    multiple: float
    rationale: str


@dataclass
class AnalysisInput:
    """Fully resolved inputs for one comps run."""

    companies: list[Company] = field(default_factory=list)
    private_benchmarks: list[PrivateBenchmark] = field(default_factory=list)
    scenarios: list[Scenario] = field(default_factory=list)
    target_ticker: str = "SNOW"
    target_name: str = ""  # display name for the target (may be non-listed)
    target_listed: Optional[bool] = None
    target_profile: dict = field(default_factory=dict)  # 搜索得到的公司画像（含 queries/sources）
    dynamics: dict = field(default_factory=dict)  # 公司动态：近期公告 / 研报 / 行业经营数据
    documents: dict = field(default_factory=dict)  # 目标公司提供材料的解读结果
    shares_outstanding: float = 0.35246  # billions
    net_debt: float = 0.41  # $B
    reference_price: float = 335.88
    as_of: str = "2026-10-08（北京时间）"
    notes: str = ""
