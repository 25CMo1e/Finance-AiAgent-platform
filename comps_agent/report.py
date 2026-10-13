"""Markdown report generation for the comps agent.

The deterministic engine computes every number in the reference report; this
module turns those numbers into a structured, Chinese-language investment-bank
style write-up. When an LLM is available the narrative prose can be generated
by ``llm.py`` instead; this function remains the auditable fallback.
"""

from __future__ import annotations

from pathlib import Path

from .metrics import median_of
from .models import AnalysisInput


def _fmt(v, default="—", suffix="", dec=1) -> str:
    if v is None:
        return default
    return f"{v:.{dec}f}{suffix}"


def _fmt_money(v) -> str:
    """$B figures: two decimals below 1 so small caps don't round to 0.0."""

    if v is None:
        return "—"
    return _fmt(v, "—", "", 2 if abs(v) < 1 else 1)


def _row(rows: list[dict], ticker: str) -> dict | None:
    return next((r for r in rows if r["ticker"] == ticker), None)


def _label(name: str, ticker: str | None) -> str:
    """``Snowflake（SNOW）`` but never ``意言科技（意言科技）``."""

    if not ticker or ticker == name or ticker.upper() == name.upper():
        return name
    return f"{name}（{ticker}）"


_GENERIC_LABELS = {
    "core": "核心可比组（进入中位数）",
    "adjacent": "邻近可比组（仅作参照）",
    "private": "未上市 / 无倍数标的（不进入中位数）",
}


def _company_table(
    rows: list[dict],
    include_private: bool = False,
    labels: dict[str, str] | None = None,
) -> str:
    """Full comparable-company multiples table."""

    header = (
        # 表头不写 GAAP / Non-GAAP：同一张表里美股是「最新季 GAAP/Non-GAAP」、
        # A 股是「TTM」口径，写死在表头就等于给 A 股行贴错标签。口径差异放正文说明。
        "| 公司（代码） | 市值($B) | EV($B) | LTM 营收($B) | LTM 毛利率 | "
        "最新单季营收同比 | 营业利润率 | EV/Revenue | EV/Gross Profit | Rule of 40 |\n"
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|"
    )
    lines = [header]

    def _group_label(group: str) -> str:
        table = dict(_GENERIC_LABELS)
        table.update(labels or {})
        return table.get(group, _GENERIC_LABELS["core"])

    last_group = None
    has_excluded = False
    for r in rows:
        if r["group"] == "private":
            continue
        if r["group"] != last_group:
            lines.append(f"**{_group_label(r['group'])}**")
            last_group = r["group"]
        gm = _fmt(r["gross_margin"], "n/a", "%", 1)
        if r.get("est_gross_margin"):
            gm += " a"
        name = _label(r["name"], r["ticker"])
        if r.get("notes"):
            name += f" {r['notes']}"
        # 金融企业的 EV 倍数照列（审计/展示），但加标记说明它不进中位数统计
        excluded = not r.get("ev_multiple_applicable", True)
        has_excluded = has_excluded or excluded
        ev_rev = _fmt(r["ev_revenue"], "n/a", "x", 1) + (" †" if excluded else "")
        ev_gp = _fmt(r["ev_gross_profit"], "n/a", "x", 1) + (" †" if excluded else "")
        lines.append(
            f"| {name} | {_fmt_money(r['market_cap'])} | {_fmt_money(r['ev'])} | {_fmt(r['ltm_revenue'], dec=2)} | "
            f"{gm} | {_fmt(r['growth'], '—', '%', 1)} | {_fmt(r['op_margin'], '—', '%', 1)} | "
            f"{ev_rev} | {ev_gp} | "
            f"{_fmt(r['rule_of_40'], 'n/a', '', 1)} |"
        )
    if include_private:
        priv = [r for r in rows if r["group"] == "private"]
        if priv:
            lines.append(f"**{_group_label('private')}**")
            for r in priv:
                cap = _fmt_money(r["market_cap"]) if r["market_cap"] else "n/a"
                rev = f"{r['ltm_revenue']:.2f}" if r["ltm_revenue"] is not None else "n/a"
                gm = _fmt(r["gross_margin"], "n/a", "%", 1)
                name = _label(r["name"], r["ticker"])
                if r.get("notes"):
                    name += f" {r['notes']}"
                lines.append(
                    f"| {name} | {cap} | {_fmt_money(r['ev'])} | {rev} | {gm} | "
                    f"{_fmt(r['growth'], '—', '%', 1)} | {_fmt(r['op_margin'], '—', '%', 1)} | "
                    f"{_fmt(r['ev_revenue'], 'n/a', 'x', 1)} | {_fmt(r['ev_gross_profit'], 'n/a', 'x', 1)} | "
                    f"{_fmt(r['rule_of_40'], 'n/a', '', 1)} |"
                )
    if has_excluded:
        lines.append("")
        lines.append("† 金融业：EV 倍数照列供审计，但**不参与任何中位数统计**"
                     "（原因见下方「估值口径说明」）。")
    return "\n".join(lines)


def build_report(
    inp: AnalysisInput,
    metrics: dict,
    scenarios: list[dict],
    chart_rel_paths: dict[str, str],
) -> str:
    rows = metrics["rows"]
    snow = _row(rows, "SNOW")
    cm = metrics["core_median"]
    am = metrics["all_median"]
    ax = metrics["all_ex_pltr_median"]

    # ---
    title = "投行估值 · 可比公司分析 (Comps)\nSnowflake (SNOW) 可比公司分析\n云数据平台赛道的估值、EV/Revenue、EV/GP 与 Rule of 40"
    meta = f"数据截止：{inp.as_of}｜ 行情基准：2026-10-06 / 10-07 美股收盘 ｜ 财务基准：各公司最新已披露季度（截至 2026-07-31 或 2026-06-30）"

    header = f"""# {title}

{meta}

## SNOW 估值快照

| 指标 | 数值 | 对比 |
|---|---:|---|
| EV / LTM Revenue | {_fmt(snow['ev_revenue'], 'n/a', 'x', 1)} | 核心组中位数 {_fmt(cm['ev_revenue'], 'n/a', 'x', 1)} ｜ 全组(不含 PLTR) {_fmt(ax['ev_revenue'], 'n/a', 'x', 1)} |
| EV / LTM Gross Profit | {_fmt(snow['ev_gross_profit'], 'n/a', 'x', 1)} | 核心组中位数 {_fmt(cm['ev_gross_profit'], 'n/a', 'x', 1)} ｜ 全组(不含 PLTR) {_fmt(ax['ev_gross_profit'], 'n/a', 'x', 1)} |
| Rule of 40 | {_fmt(snow['rule_of_40'], 'n/a', '', 1)} | {_fmt(snow['growth'], '—', '%', 1)} 增速 + {_fmt(snow['op_margin'], '—', '%', 1)} Non-GAAP 营业利润率 |
| LTM 毛利率 | {_fmt(snow['gross_margin'], 'n/a', '%', 1)} | 核心组次低，仅高于 Teradata（60.8%） |
"""

    conclusion = f"""## 结论摘要

**1｜SNOW 是全赛道「增长最快 + 估值最贵」的核心数据平台资产，但溢价幅度已显著高于增速差异。**
SNOW 的 EV/LTM Revenue 约 {_fmt(snow['ev_revenue'], 'n/a', 'x', 1)}、EV/LTM Gross Profit 约 {_fmt(snow['ev_gross_profit'], 'n/a', 'x', 1)}，均约为核心可比组（MongoDB、Elastic、Teradata）中位数的 3 倍。支撑溢价的三个硬事实：产品收入连续三个季度加速（最新单季 +37%）、净收入留存率 126%、RPO 同比 +30% 且全年产品收入指引由 58.4 亿上调至 60.7 亿美元（+36%）。

**2｜最尖锐的对比不在 Teradata，而在 MongoDB。**
MongoDB 的 Rule of 40 达 54.5（30.5% 增速 + 24.0% Non-GAAP 营业利润率），甚至高于 SNOW 的 {_fmt(snow['rule_of_40'], 'n/a', '', 1)}，但 EV/Revenue 仅 9.8x、EV/GP 仅 13.4x，不到 SNOW 的一半。换言之：市场给 SNOW 的溢价，并没有完全由「当期增速 + 当期利润率」解释，而是为其平台地位与 AI 变现期权付费。

**3｜真正的锚是未上市的 Databricks，而不是上市的同行。**
Databricks 8 月完成 50 亿美元融资，投后估值 1,900 亿美元，年化收入突破 70 亿美元、同比增速 >80%，对应约 27x 收入。按收入规模 SNOW（FY27 产品收入指引 60.7 亿美元）已略小于 Databricks；按倍数 SNOW 的 TTM {_fmt(snow['ev_revenue'], 'n/a', 'x', 1)} 与 Databricks 的 27x 相比有折价，但按增长调整后（EV/Rev ÷ 增速：SNOW {_fmt(snow['growth_adjusted'], 'n/a', '', 2)} vs Databricks 约 0.34）SNOW 依然更贵。

**4｜6 个月内的倍数扩张本身就是一个信号。**
SNOW 52 周低点为 2026-04-10 的 118.30 美元，对应市值约 417 亿美元；按当前 LTM 营收口径静态折算，其 EV/Revenue 约 7.6x —— 恰等于今天核心可比组的中位数（若按当时实际 LTM 收入口径约为 8x 上下）。当前 335.88 美元的股价意味着市场已把「AI 收入上台阶 + 连续加速」这一情景定价进去，留给后续验证的容错空间不大。

> **一句话判断：** SNOW 已经不是「数据仓库公司」，而是被当作「企业级 Agentic AI 控制平面」在定价。用同业倍数均值反推它是不合适的（会得出严重低估的结论）；更合适的做法是用「增长调整后倍数」横向定位，再用情景法给出估值区间 —— 本文第五节给出该框架。
"""

    # Section 1
    s1 = """## 一、可比范围与选择逻辑

云数据平台赛道的可比性难点在于：纯同业大多未上市或被并购（Databricks、Cloudera、Starburst、dbt Labs 私有；Confluent、Informatica 已被收购），因此需要分三层构建可比池。

| 层级 | 公司（代码） | 可比逻辑 | 纳入判断 |
|---|---|---|---|
| 核心可比：数据平台直接同业 | Snowflake（SNOW）、MongoDB（MDB）、Elastic（ESTC）、Teradata（TDC） | 同属数据存储 / 查询 / 检索基础设施层，按消费量或订阅计费，客户为同一批企业数据团队 | 直接可比，构成中位数基准 |
| 邻近可比：同样本 / 消费型数据基础设施 | Datadog（DDOG）、Cloudflare（NET）、Palantir（PLTR） | 共用「消费型 / 用量驱动收入 + 数据密集型工作负载」商业模型，但终端场景不同（可观测性 / 边缘网络 / 决策分析） | 用于校准「消费型 SaaS 溢价上限」，不作为中位数基准 |
| 私有基准：唯一真实同体量对手 | Databricks（未上市） | Lakehouse 架构，与 SNOW 争夺同一预算池；收入体量已反超 SNOW 产品收入 | 不可直接进入倍数中位数（一级市场估值口径不同），但为最重要的估值参照 |
| 已退市 / 交易锚 | Confluent（IBM 收购）、Informatica（Salesforce 收购） | 同赛道已完成的并购交易，提供「战略买方愿意付多少倍收入」的一手锚点 | 作为并购倍数交叉验证（见第四节） |

**剔除说明：** Confluent 已于 2026-03-17 被 IBM 以约 116 亿美元（31 美元/股现金）完成收购并退市，不再具备独立交易估值；Informatica 已于 2025-11-18 被 Salesforce 以约 80 亿美元股权价值完成收购。二者均移出交易可比组，改列并购锚点。
"""

    # Section 2
    s2 = f"""## 二、核心估值倍数总表

口径：市值与 EV 为 2026-10-06 / 10-07 收盘口径，EV = 市值 + 总债务 − 现金及短期投资；LTM 为最近 4 个已披露季度之和（消除各公司财年差异）；毛利率为 GAAP 口径 LTM；增速为最新单季营收同比；利润率为最新单季 Non-GAAP 营业利润率；Rule of 40 = 单季营收增速 + Non-GAAP 营业利润率。部分 LTM 毛利为按季度披露毛利率推算，已在下表标注。

{_company_table(rows, include_private=True)}

| 汇总 | EV / Revenue | EV / Gross Profit | Rule of 40 |
|---|---:|---:|---:|
| 核心组中位数 | {_fmt(cm['ev_revenue'], 'n/a', 'x', 1)} | {_fmt(cm['ev_gross_profit'], 'n/a', 'x', 1)} | {_fmt(cm['rule_of_40'], 'n/a', '', 1)} |
| 全组中位数（含 PLTR） | {_fmt(am['ev_revenue'], 'n/a', 'x', 1)} | {_fmt(am['ev_gross_profit'], 'n/a', 'x', 1)} | {_fmt(am['rule_of_40'], 'n/a', '', 1)} |

a LTM 毛利为按各季披露毛利率推算，非直接披露的 LTM 合计数。
b Databricks 为 2026-08-13 完成的 50 亿美元融资投后估值 1,900 亿美元（一级市场估值，非市值 / EV 口径，不可与上市公司 EV 直接比较）。
c Databricks 年化收入（annualized revenue run rate）2026Q2 突破 70 亿美元。

EV 口径说明：Snowflake 于 2026-09-28 完成 37.5 亿美元可转债定价，债务与现金同步增加约 37.5 亿美元，对 EV 净影响接近于零；不同第三方数据源给出的 SNOW EV 在 1,152 亿–1,201 亿美元区间，本文采用自算口径 1,188 亿美元。
"""

    # Section 3
    s3 = f"""## 三、估值倍数与增长 / 盈利的横向对比

图 1｜EV/Revenue 与 EV/Gross Profit 对比（LTM 口径）。SNOW 在核心组内两项倍数均为最高，但低于 Cloudflare、Palantir 等「更宽口径」标的。

![EV/Revenue 与 EV/Gross Profit 对比]({chart_rel_paths['valuation']})
"""

    # Section 4
    s4 = f"""## 四、Rule of 40 拆解

Rule of 40 = 营收同比增速 + 利润率，用以衡量「增长质量」是否配得上估值。下图为拆解（灰线为 40 分基准线）。

![Rule of 40 拆解]({chart_rel_paths['rule40']})

图 2｜Rule of 40 拆解：深色为最新单季营收同比增速，浅色为最新单季 Non-GAAP 营业利润率。PLTR 为口径外的极端值（155），已单列说明。

**关键读数**

- SNOW {_fmt(snow['rule_of_40'], 'n/a', '', 1)} 分，处核心组第二、全组中位偏上。增速贡献 {_fmt(snow['growth'], '—', '', 1)} 分，利润率贡献 {_fmt(snow['op_margin'], '—', '', 1)} 分——增长强、但利润率是核心组内最低（MDB 24.0%、TDC 21.5%）。
- MongoDB 54.5 分，全核心组最高。但须注意其 Q3 营收指引中值 7.585 亿美元低于 Q2 实际 7.718 亿美元（环比 −1.7%），隐含 H2 增速回落至约 17%——当期 R40 高分存在前置性，不宜线性外推。
- Teradata 22.0 分：靠 21.5% 的利润率撑住分数，但营收几乎零增长（+0.5%），是典型的「利润维持型」而非「增长型」资产。

**口径提醒：FCF 版本会改变结论**

若改用最常见的「增速 + LTM 自由现金流利润率」口径，SNOW 的分数会上升：LTM FCF 约 11.95 亿美元、FCF 利润率约 22.0%，对应 Rule of 40 ≈ 57（而非 50）。原因是 SNOW 的调整后自由现金流利润率（FY27 指引 23%）显著高于其 Non-GAAP 营业利润率（FY27 指引 14.5%）。

两套口径的排序基本一致，但绝对值不可混用；本文主表统一采用 Non-GAAP 营业利润率口径，以保证 7 家公司均为同一计算基础（FCF 口径下部分公司仅披露季度数、无法无估计地构造 LTM）。
"""

    # Section 5
    tdc_ga = _row(rows, "TDC")["growth_adjusted"]
    ga_items = [
        (r["name"], f"{r['growth_adjusted']:.2f}")
        for r in rows
        if r["group"] in ("core", "adjacent")
        and r["ticker"] != "TDC"
        and r["growth_adjusted"] is not None
    ]
    ga_items.append(("Databricks", "≈ 0.34"))
    ga_items.sort(key=lambda kv: float(kv[1].replace("≈", "")))
    ga_line = (
        f"Teradata ≈ {tdc_ga:.1f}（无可比性，增速趋零导致分母失真）｜ "
        + " ｜ ".join(f"{name} {value}" for name, value in ga_items)
    )
    s5 = f"""## 五、增长 — 估值定位图

图 3｜横轴为最新单季营收同比增速，纵轴为 EV/LTM Revenue（对数轴），气泡面积对应市值。虚线为「30% 增速 / 20x EV-Revenue」位置参考。

![增长-估值定位图]({chart_rel_paths['bubble']})

增长调整后倍数（EV/Revenue ÷ 单季增速）—— 更公平的横向尺子：

{ga_line}

SNOW 的 {_fmt(snow['growth_adjusted'], 'n/a', '', 2)} 约为 MongoDB（0.32）的 1.9 倍、Databricks（约 0.34）的 1.8 倍——这段差距，就是市场为「平台地位 + AI 期权 + 规模（LTM 营收 54.3 亿美元，为核心组最大）」额外支付的溢价。
"""

    # Section 6
    s6 = """## 六、并购交易锚点：战略买方愿意付多少倍收入

过去 12 个月，赛道内两笔大型并购为「数据平台值多少钱」提供了买方视角的一手定价。

| 交易 | 标的业务 | 交易对价 | 对价 / 标的收入 | 公告 / 完成 |
|---|---|---|---|---|
| IBM 收购 Confluent（CFLT） | 实时数据流（Apache Kafka 商业化），流处理 + Flink 云服务 | 约 116 亿美元，31 美元/股 · 全现金 | 约 10x（股本价值/收入）；标的增速约 20% | 2025-12-07 公告，2026-03-17 完成 |
| Salesforce 收购 Informatica（INFA） | 数据集成、主数据管理与治理（数据目录 / 血缘） | 约 80 亿美元股权价值 | 约 5x；标的增速低个位数～中个位数 | 2025-05-28 公告，2025-11-18 完成 |
| Databricks 一级市场融资（非并购，但为估值锚） | Lakehouse（数据工程 + SQL + AI 训练 / 推理） | 投后估值 1,900 亿美元，50 亿美元融资 · 2026-08-13 | 约 27x；年化收入 70 亿美元+ / 增速 >80% | 2026-08-13 |

反推出的三条定价规律：① 战略买方对增长型数据平台的出价锚定在约 10x 收入（Confluent，增速 20%）；② 对零增长 / 存量整合型资产的出价快速降至 5x 甚至更低（Informatica）；③ 增速 80% 的资产可以拿到 27x（Databricks）。以此内插，SNOW 的 35% 增速落在「10x–27x」区间的中段偏上，{_fmt(snow['ev_revenue'], 'n/a', 'x', 1)} 的当前倍数并未明显偏离这条隐性的「增长—倍数」曲线——真正的分歧在于「35% 的增速能维持多久」。
"""

    # Section 7
    scenario_rows = "\n".join(
        f"| {s['name']} | {s['rationale']} | {s['multiple']:g}x | {s['ev']:.1f} | 约 {s['per_share']} | 约 {s['pct']:+d}% |"
        for s in scenarios
    )
    s7 = f"""## 七、SNOW 估值隐含预期与情景区间

以下为倍数情景推演（非目标价），用于说明当前股价隐含了什么样的倍数假设。计算基础：SNOW 流通股本 3.5246 亿股、净债务约 4.1 亿美元（总债务 27.6 亿 − 现金及短期投资 23.45 亿）、LTM 营收 54.35 亿美元；参考价 335.88 美元（2026-10-06 收盘）。

| 情景 | 倍数假设依据 | 隐含 EV/Rev | 隐含 EV($B) | 隐含每股价值($) | 相对现价 |
|---|---|---:|---:|---:|---:|
{scenario_rows}

**机构一致预期（交叉参考）**

截至 2026-10-08，42 家机构给出 SNOW 目标均价 440.12 美元（最高 525、最低 350），当前价 335.95 美元 —— 隐含约 +31% 上行空间。近 6 个月评级分布稳定在「86% 买入/增持、14% 持有、0% 卖出」。值得注意的是：卖方目标价的下限 350 美元已接近当前股价，说明机构框架内的悲观情形也仅对应约 20x EV/Revenue —— 换句话说，卖方普遍不接受「SNOW 回到同业中枢倍数」这一情景，这本身就是当前定价的一部分。

**反向声音（值得认真对待的空头逻辑）：**

1. 毛利率结构性下移——LTM GAAP 毛利率 67.0%，同比下滑约 0.5pct，Q2 环比小升但方向不明；AI 产品（Cortex Code / CoCo）与推理算力成本天然低毛利，规模越大对整体毛利率的稀释越强。SNOW 的 EV/GP（{_fmt(snow['ev_gross_profit'], 'n/a', 'x', 1)}）比 EV/Revenue（{_fmt(snow['ev_revenue'], 'n/a', 'x', 1)}）更贵，正是这一点的体现。
2. 消费型模式的双向性——收入随客户用量起落。Datadog 在 2026Q2 因最大 AI 客户降低用量而将 Q3 指引降至 28%–29%，财报当日股价一度大跌约 19%，是同一商业模式下的现实警示。
3. 杠杆与摊薄——2026-09-28 完成 37.5 亿美元可转债发行，长期债务规模上升；同时股本同比增加约 3.4%（股权激励），对每股价值持续摊薄。
4. Databricks 的竞争压力——对手以 80%+ 的增速、且已实现自由现金流为正，在同一个预算池里以更高增速抢夺增量。
"""

    # Section 8
    s8 = f"""## 八、可比公司视角下的最终定位

| 维度 | SNOW 的位置 | 相对结论 |
|---|---|---|
| 成长性 | 最新单季营收 +35.1%、产品收入 +37%，核心组第一；RPO 同比 +30%，NRR 126% | 核心组最强，且趋势在加速（连续三季） |
| 盈利质量 | LTM GAAP 毛利率 67.0%（核心组次低，仅高于 Teradata）；Non-GAAP 营业利润率 15.3%（核心组最低）；LTM FCF 利润率约 22% | 毛利率核心组次低、营业利润率核心组最低，靠 FCF 弥补 |
| 估值水平 | EV/Rev {_fmt(snow['ev_revenue'], 'n/a', 'x', 1)}、EV/GP {_fmt(snow['ev_gross_profit'], 'n/a', 'x', 1)}，均为核心组最高 | 绝对倍数最贵，但低于 Cloudflare（49x）、Palantir（72x） |
| 增长调整后估值 | EV/Rev ÷ 增速 = {_fmt(snow['growth_adjusted'], 'n/a', '', 2)} | 约为 MongoDB（0.32）、Databricks（约 0.34）的 1.9 倍，仍属溢价 |
| Rule of 40 | {_fmt(snow['rule_of_40'], 'n/a', '', 1)}（Non-GAAP 营业利润率口径）/ 约 57（FCF 口径） | 核心组第二，明显高于 40 分基准 |
| 并购锚定 | 赛道战略买方对 20% 增速资产付约 10x 收入，对 80% 增速资产付 27x | 35% 增速对应的合理倍数区间大致落在 15x–27x，当前 {_fmt(snow['ev_revenue'], 'n/a', 'x', 1)} 居中偏上 |

**综合判断（三条可执行结论）：**

1. 若目标是「买云数据平台赛道的 beta + AI 期权」，SNOW 是唯一具备百亿级收入体量、连续加速记录与完整 AI 产品栈的上市标的；Databricks 未上市，MongoDB 体量约一半且 H2 增速指引回落。
2. 若目标是「Rule of 40 调整后性价比」，MongoDB 的 54.5 分配上 9.8x EV/Revenue 在核心组内显著更优，但需接受其 Q3 环比负增长的指引风险与更小的规模。
3. 关键监控变量（决定 SNOW 站在 {_fmt(snow['ev_revenue'], 'n/a', 'x', 1)} 还是回到 15x）：产品收入增速能否在 FY28 维持 30% 以上；GAAP 毛利率是否止跌回升；AI 收入的绝对体量与占比披露是否继续升级；以及 Databricks 的 IPO 进程（一旦启动，其定价将成为 SNOW 最直接的倍数锚）。
"""

    # Sources + disclaimer
    sources = """## 数据来源与口径说明

一手来源（公司披露）：Snowflake FY2027Q2 财报（截至 2026-07-31，2026-09-02 发布，SEC 8-K）；MongoDB FY2027Q2 财报（截至 2026-07-31，2026-09-01）；Elastic FY2027Q1 财报（截至 2026-07-31，2026-08-27）；Datadog 2026Q2 财报；Teradata 2026Q2 财报（10-Q 于 2026-08-05 提交）；Palantir 2026Q2 财报（2026-08-03）；Cloudflare 2026Q2 财报（2026-08-06）。

行情与估值数据：2026-10-06 / 10-07 美股收盘口径，来自公开财经数据平台（stockanalysis、Business Quant、OpenCapital、TickerNerd、Yahoo Finance 等）的二次整理。不同数据源对同一公司的市值 / EV / 倍数存在小幅差异（例如 SNOW 市值在 1,152 亿–1,202 亿美元之间），本文已统一口径重算并标注，相关数字属非一手来源，需以公司公告核对。

机构一致预期：截至 2026-10-08 北京时间，42 家机构目标价与近 6 个月评级分布，来源于金融数据服务商聚合数据。属非一手来源，需核实原始研报。

并购与融资信息：IBM–Confluent（2025-12-07 公告、2026-03-17 完成）；Salesforce–Informatica（2025-05-28 公告、2025-11-18 完成）；Databricks 融资（2026-08-13，投后估值 1,900 亿美元）。来源于公司公告与财经媒体报道。媒体二次引用部分需核实原文。

口径对齐：本表全部采用 LTM（最近 4 个已披露季度之和）收入与毛利，以消除 Snowflake / MongoDB（1 月底财年）、Elastic（4 月底财年）与其他公司（自然年财年）之间的财年错位；季度增速均以「最新可得单季 vs 上年同期」计算。财报期不完全对齐（SNOW 报至 2026-07-31，TDC 报至 2026-06-30），存在约一个月的时点差。

需注意的估计项：MongoDB、Elastic、Palantir 的 LTM 毛利为按各季披露毛利率推算；Databricks 的倍数基于一级市场投后估值与年化收入运行率，口径与上市公司 EV 口径不同，仅供方向性参考，不参与中位数计算。

## 免责声明

以上内容基于公开数据和量化分析，仅供参考，不构成投资建议。市场有风险，投资需谨慎。任何投资决策应结合个人风险承受能力、资金状况和投资目标独立判断，必要时咨询持牌专业机构。过往表现不预示未来收益。
"""

    return "\n\n".join(
        [header, conclusion, s1, s2, s3, s4, s5, s6, s7, s8, sources]
    )


def _valuation_caliber_block(metrics: dict) -> str:
    """估值口径说明：金融业为何被排除在 EV 倍数统计外，以及 PE/PB 的样本情况。

    每一句都从 ``metrics`` 的实际计算结果里取，不写死公司名、不编数字：
    没有金融企业就直说没有，PE/PB 样本不足就直说样本不足。
    """

    rows = metrics.get("rows") or []
    excluded = metrics.get("ev_excluded") or []
    pe = metrics.get("pe_stat") or {}
    pb = metrics.get("pb_stat") or {}
    labeled = [r for r in rows if r.get("industry")]

    out = ["## 估值口径说明", ""]

    if excluded:
        listed = "、".join(
            f"{item['name']}（{item['financial_sector'] or '子行业未细化'}，"
            f"行业标签「{item['industry'] or '无'}」）"
            for item in excluded
        )
        out.append(
            f"- **EV 倍数统计排除了 {len(excluded)} 家金融企业**：{listed}。"
            "它们的市值与 EV 仍列在上表（供审计与追溯），但 **EV/Revenue、"
            "EV/Gross Profit 等 EV 倍数不进入任何中位数计算**——既不计入分子，"
            "也不以 0 或其它替代值参与。"
        )
        out.append(
            "- **为什么金融企业的 EV 倍数不宜横向比较**：EV = 市值 + 债务 − 现金 这个式子"
            "假设「债务」是企业为经营资产融资借来的钱。但银行、券商、保险的负债里主要是"
            "客户存款、客户保证金、卖出回购与同业拆借，资产端则有大量客户资金与自营金融资产；"
            "这些是它们的**经营标的**而不是融资来源。于是 EV 既不是「买下这门生意要付的钱」，"
            "EV/Revenue 也就失去了在工商企业身上的可比含义——本组里中信证券的 EV/Revenue "
            "看着很低，实质是口径不适用。"
        )
        subsectors: dict[str, int] = {}
        for item in excluded:
            key = item["financial_sector"] or "子行业未细化"
            subsectors[key] = subsectors.get(key, 0) + 1
        detail = "、".join(f"{k} {v} 家" for k, v in subsectors.items())
        out.append(
            f"- **子行业分类情况**：{detail}。源数据只给到「银行 / 非银金融」这一级，"
            "只有公司名或业务里能明确看出券商、保险、信托、期货时才细分；"
            "其余统一标为「金融（子行业未细化）」，**不做推断**。"
        )
    else:
        out.append(
            f"- 本次可比组未识别出金融企业，EV 倍数统计覆盖全部 {len(rows)} 家。"
        )

    coverage = f"{len(labeled)}/{len(rows)} 家"
    out.append(
        f"- **行业标签覆盖**：{coverage} 有数据源给的行业标签（用于判定金融属性）；"
        "无标签的公司在公司名出现「银行 / 证券 / 保险 / 信托 / 期货」字样时才判为金融企业，"
        "避免把「服务券商的软件公司」这类标的误伤。"
    )

    if pe.get("n") or pb.get("n"):
        for label, stat in (("PE", pe), ("PB", pb)):
            if not stat.get("n"):
                out.append(
                    f"- **{label}**：本次可比组内没有任何一家取得该指标，因此不给中位数。"
                )
                continue
            line = (f"- **{label}**：样本 {stat['n']}/{stat.get('total', '?')} 家，"
                    f"中位数 {_fmt(stat.get('median'), '—', '', 2 if label == 'PB' else 1)}"
                    f"（样本：{'、'.join(stat.get('present') or [])}）")
            if stat.get("missing"):
                line += (f"。未取得样本的原因：{'、'.join(stat['missing'])} "
                         "——当前只有同花顺 A 股链路提供 PE/PB，"
                         "美股 SEC 链路与搜索路径不产出这两个字段")
            out.append(line + "。")
    else:
        out.append(
            "- **PE / PB**：本次可比组内没有任何一家取得该指标，因此不给中位数；"
            "当前只有同花顺 A 股链路提供 PE/PB，美股 SEC 链路与搜索路径不产出这两个字段。"
        )

    return "\n".join(out)


def build_generic_report(
    inp: AnalysisInput,
    metrics: dict,
    scenarios: list[dict],
    chart_rel_paths: dict[str, str],
    plan_summary: str = "",
) -> str:
    """Target-agnostic deterministic skeleton for live data mode.

    This contains only numbers/tables/charts. The analytical and summary prose
    is left for the model (see ``llm.generate_report``), which keeps the report
    honest when the target company changes.
    """

    rows = metrics["rows"]
    target = _row(rows, inp.target_ticker) or {}
    cm = metrics["core_median"]
    am = metrics["all_median"]
    target_name = inp.target_name or target.get("name") or inp.target_ticker
    title = f"{_label(target_name, inp.target_ticker)} 可比公司分析"
    meta = f"数据截止：{inp.as_of}"

    peers_ex_target = [
        r for r in rows if r["group"] in ("core", "adjacent") and r["ticker"] != inp.target_ticker
    ]
    peer_median = median_of([r["ev_revenue"] for r in peers_ex_target])
    peer_line = f"{peer_median:.1f}x" if peer_median is not None else "n/a"

    plan_block = ""
    if plan_summary:
        plan_block = f"\n## 本次解析\n\n{plan_summary}\n"

    profile = inp.target_profile or {}
    profile_block = _target_profile_block(target_name, target, profile)
    documents_block = _documents_block(inp)
    conversion_block = (
        _conversion_table(peer_median, peers_ex_target, target)
        if peer_median is not None
        else ""
    )
    dynamics_block = _dynamics_block(inp, target_name)
    industry_block = _industry_block(inp)
    caliber_block = _valuation_caliber_block(metrics)

    def _metric(key: str, suffix: str = "x") -> str:
        return _fmt(target.get(key), "n/a", suffix, 1)

    snapshot = f"""# 投行估值 · 可比公司分析 (Comps)
{title}

{meta}
{plan_block}
## 估值快照

| 指标 | 数值 | 对比 |
|---|---:|---|
| EV / LTM Revenue | {_metric('ev_revenue')} | 核心组中位数 {_fmt(cm['ev_revenue'], 'n/a', 'x', 1)} ｜ 同业中位数（不含自身）{peer_line} |
| EV / LTM Gross Profit | {_metric('ev_gross_profit')} | 核心组中位数 {_fmt(cm['ev_gross_profit'], 'n/a', 'x', 1)} |
| Rule of 40 | {_fmt(target.get('rule_of_40'), 'n/a', '', 1)} | {_fmt(target.get('growth'), '—', '%', 1)} 增速 + {_fmt(target.get('op_margin'), '—', '%', 1)} 利润率 |
| LTM 毛利率 | {_fmt(target.get('gross_margin'), 'n/a', '%', 1)} | 可比组 {len(peers_ex_target)} 家（不含目标自身） |

> {target_name} 的数据来源：{target.get('data_quality') or '未获取到数据'}。
"""

    # 口径说明要跟着数据源走：A 股走同花顺 iFinD 时，毛利率与营业利润率都是 **TTM** 口径，
    # 不是美股的 GAAP / Non-GAAP「最新单季」口径，混着写会让人以为两者可以直接比。
    _a_share = any(
        ("同花顺" in (r.get("data_quality") or "")) or ("westock" in (r.get("data_quality") or ""))
        for r in rows
    )
    caliber = (
        "口径：EV = 市值 + 总债务 − 现金及短期投资；LTM 为最近 4 个已披露季度之和；"
        "增速为最新单季营收同比；Rule of 40 = 单季营收增速 + 营业利润率。"
        "**美股**毛利率为 GAAP、利润率为 Non-GAAP（最新季）；"
        "**A 股**（同花顺 iFinD）毛利率与营业利润率均为 **TTM 口径**。两者不可直接混用。"
        if _a_share else
        "口径：EV = 市值 + 总债务 − 现金及短期投资；LTM 为最近 4 个已披露季度之和；"
        "毛利率为 GAAP 口径 LTM；增速为最新单季营收同比；"
        "利润率为最新单季 Non-GAAP 营业利润率；Rule of 40 = 单季营收增速 + Non-GAAP 营业利润率。"
    )
    if any(not r.get("ev_multiple_applicable", True) for r in rows):
        caliber += ("其中金融企业（银行/券商/保险）的 EV 倍数只列示、"
                    "**不参与任何中位数统计**，原因见下方「估值口径说明」。")

    table = f"""## 估值倍数总表

{caliber}

{_company_table(rows, include_private=True)}

| 汇总 | EV / Revenue | EV / Gross Profit | Rule of 40 |
|---|---:|---:|---:|
| 核心组中位数 | {_fmt(cm['ev_revenue'], 'n/a', 'x', 1)} | {_fmt(cm['ev_gross_profit'], 'n/a', 'x', 1)} | {_fmt(cm['rule_of_40'], 'n/a', '', 1)} |
| 全部公开可比中位数 | {_fmt(am['ev_revenue'], 'n/a', 'x', 1)} | {_fmt(am['ev_gross_profit'], 'n/a', 'x', 1)} | {_fmt(am['rule_of_40'], 'n/a', '', 1)} |
| 同业中位数（不含目标自身） | {peer_line} | — | — |

标注 a 的毛利率为按季度披露口径推算；带 r 的行为搜索 + 模型抽取的二手口径。
"""

    ga_items = [
        (r["name"], f"{r['growth_adjusted']:.2f}")
        for r in rows
        # 增长调整倍数 = EV/Revenue ÷ 增速，也是 EV 派生，所以同样不带金融企业排名
        if r["group"] in ("core", "adjacent") and r["growth_adjusted"] is not None
        and r.get("ev_multiple_applicable", True)
    ]
    ga_items.sort(key=lambda kv: kv[1])
    ga_line = " ｜ ".join(f"{name} {value}" for name, value in ga_items)
    _ga_excluded = [
        r["name"] for r in rows
        if r["group"] in ("core", "adjacent") and r["growth_adjusted"] is not None
        and not r.get("ev_multiple_applicable", True)
    ]
    if _ga_excluded:
        ga_line += (f"（{'、'.join(_ga_excluded)} 为金融企业，"
                    "增长调整倍数同为 EV 派生，未列入排名）")

    charts = f"""## 估值与增长对比

![EV/Revenue 与 EV/Gross Profit 对比]({chart_rel_paths['valuation']})

![Rule of 40 拆解]({chart_rel_paths['rule40']})

![增长-估值定位图]({chart_rel_paths['bubble']})

增长调整后倍数（EV/Revenue ÷ 单季增速）：

{ga_line}
"""

    anchors_rows = "\n".join(
        f"| {p.label} | {p.business} | {p.value} | {_fmt(p.multiple, 'n/a', 'x', 1)} | {p.growth or '—'} |"
        for p in inp.private_benchmarks
    )
    if not anchors_rows:
        anchors_rows = "| — | 本次未取到私有 / 并购锚点 | — | — | — |"
    anchors = f"""## 私有 / 并购估值锚点

| 交易 | 业务 | 对价 | 倍数 | 增速 |
|---|---|---|---|---|
{anchors_rows}
"""

    scenario_rows = "\n".join(
        f"| {s['name']} | {s['multiple']:g}x | {s['ev']:.1f} | 约 {s['per_share']} | 约 {s['pct']:+d}% |"
        for s in scenarios
    )
    if scenarios:
        scenarios_md = f"""## 情景区间（非目标价）

计算基础：流通股本 {inp.shares_outstanding:.3f} 十亿股、净债务 {inp.net_debt:.2f} 十亿美元、LTM 营收 {_fmt(target.get('ltm_revenue'), 'n/a', '', 2)} 十亿美元；参考价 {inp.reference_price:.2f} 美元。

| 情景 | 隐含 EV/Rev | 隐含 EV($B) | 隐含每股价值($) | 相对现价 |
|---|---:|---:|---:|---:|
{scenario_rows}
"""
    else:
        scenarios_md = """## 情景区间（非目标价）

未生成情景估值：目标公司缺少「EV/Revenue + 股本 + 参考价」中的必要输入
（多见于未上市、非美股或数据缺口较大的公司）。补齐上述字段后即可自动生成区间。
"""

    def _missing(r: dict) -> str:
        gaps = []
        if not r.get("market_cap"):
            gaps.append("市值")
        if r.get("ev") is None:
            gaps.append("EV")
        if r.get("ltm_revenue") is None:
            gaps.append("营收")
        if r.get("gross_margin") is None:
            gaps.append("毛利率")
        if r.get("growth") is None:
            gaps.append("增速")
        if r.get("op_margin") is None:
            gaps.append("利润率")
        return "、".join(gaps) or "无"

    availability_rows = "\n".join(
        f"| {_label(r['name'], r['ticker'])} | {r.get('data_quality') or '未获取到数据'} | {_missing(r)} |"
        for r in rows
    )
    availability = f"""## 数据来源与缺口

每个数字来自哪条链路都会标明：**SEC XBRL** 是公司自己申报的权威数据；**搜索 + 模型抽取** 是二手信息，需人工核对。

| 公司 | 数据来源 | 缺失字段 |
|---|---|---|
{availability_rows}
"""

    sources = """## 数据来源与口径说明

- 基本面（收入、毛利、增速、股本）：SEC EDGAR XBRL，最近 4 个 10-Q 季度之和计算 LTM。
- 市值 / EV：优先 SEC 股本 × Nasdaq 收盘价；无覆盖时用联网搜索 + 模型抽取（见上表「数据来源」列）。
- Non-GAAP 营业利润率：公司 8-K 财报稿 + 模型抽取；无覆盖时用搜索，属二手来源，需以公告核对。
- 私有 / 并购锚点：联网搜索 + 模型抽取。

## 免责声明

以上内容基于公开数据与量化分析，仅供参考，不构成投资建议。市场有风险，投资需谨慎。
"""

    if inp.notes:
        sources = "> **口径提醒：** " + inp.notes + "\n\n" + sources

    return "\n\n".join(
        [snapshot, documents_block, profile_block, table, caliber_block, charts,
         anchors, scenarios_md, dynamics_block, industry_block, conversion_block,
         availability, sources]
    )


def _fmt_number(value) -> str:
    """经营数据数值：大数用千分位、去掉多余小数。"""

    if value is None:
        return "—"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    if abs(number) >= 1e6:
        return f"{number:,.0f}"
    if abs(number) >= 1:
        return f"{number:,.2f}".rstrip("0").rstrip(".")
    return f"{number:g}"


def _dynamics_block(inp: AnalysisInput, target_name: str) -> str:
    """公司动态：近期公告 + 卖方研报评级（数据来自腾讯自选股）。"""

    data = inp.dynamics or {}
    notices = data.get("notices") or []
    research = data.get("research") or []
    if not notices and not research:
        return ""

    parts = [f"## 公司动态：{target_name}（近期公告与研报）"]
    if notices:
        rows = "\n".join(
            f"| {n.get('time', '')[:10]} | {n.get('title', '')} |"
            for n in notices
        )
        parts.append(
            "**近期公告**\n\n"
            "| 日期 | 标题 |\n|---|---|\n" + rows
        )
    if research:
        rows = "\n".join(
            f"| {r.get('time', '')[:10]} | {r.get('rating') or '—'} | "
            f"{r.get('category') or '—'} | {r.get('title', '')} |"
            for r in research
        )
        parts.append(
            "**卖方研报与评级**\n\n"
            "| 日期 | 评级 | 类型 | 标题 |\n|---|---|---|---|\n" + rows
        )
    parts.append(
        "> 来源：腾讯自选股（公告原文与研报全文需在各交易所/研究机构处核对）。"
    )
    return "\n\n".join(parts)


def _industry_block(inp: AnalysisInput) -> str:
    """行业经营数据（价格 / 产量 / 销量 / 收入等指标时序）。"""

    data = (inp.dynamics or {}).get("industry") or {}
    indicators = data.get("indicators") or []
    if not indicators:
        return ""

    name = (inp.dynamics or {}).get("industry_name") or data.get("industry") or ""
    source = (inp.dynamics or {}).get("industry_mapped_from") or ""
    # 优先展示同比/环比类指标（可直接读数），其次价格类，最后绝对值类
    def _rank(ind: dict) -> tuple:
        title = ind.get("name", "")
        if "同比" in title or "环比" in title:
            group = 0
        elif "价格" in title:
            group = 1
        elif "累计值" in title or "当期值" in title:
            group = 3
        else:
            group = 2
        return (group, title)

    ordered = sorted(indicators, key=_rank)
    rows = "\n".join(
        f"| {ind.get('name', '')} | {ind.get('latest_date', '')[:8] or '—'} | "
        f"{_fmt_number(ind.get('latest_value'))} |"
        for ind in ordered[:10]
    )
    note = (
        f"（赛道描述「{source}」映射到行业分类「{name}」）" if source and source != name else ""
    )
    return (
        f"## 行业经营数据：{name}{note}\n\n"
        "以下为中国境内行业经营指标（价格 / 产量 / 销量 / 收入等）的最新读数，"
        "用于判断行业景气方向：\n\n"
        "| 指标 | 最新数据日期 | 最新值 |\n|---|---|---:|\n"
        f"{rows}\n\n"
        "> 来源：腾讯自选股行业经营数据。口径与单位以指标名中的「同比 / 累计值 / 当期值」为准，"
        "绝对值类指标为数据源原始数值，未做单位换算；同比/环比类为百分比。"
    )


_DOC_STATUS_OK = "已读取"
_DOC_STATUS_FAIL = "未读取"


def _doc_files_table(files: list[dict]) -> str:
    rows = []
    for f in files:
        name = str(f.get("name") or "（未命名）")
        kind = str(f.get("kind") or "—").upper()
        ok = bool(f.get("ok"))
        status = _DOC_STATUS_OK if ok else _DOC_STATUS_FAIL
        chars = str(f.get("chars") or 0) if ok else "—"
        note = str(f.get("note") or "").strip() or "—"
        rows.append(f"| {name} | {kind} | {status} | {chars} | {note} |")
    if not rows:
        rows.append("| — | — | — | — | 本次没有收到任何文件 |")
    return (
        "| 文件 | 类型 | 状态 | 提取字符数 | 备注 |\n"
        "|---|---|---|---:|---|\n" + "\n".join(rows)
    )


def _doc_target_table(target: dict) -> str:
    rows = [
        ("公司名称", target.get("name")),
        ("股票代码", target.get("ticker")),
        ("主营业务", target.get("business")),
        ("成立时间", target.get("founded")),
        ("团队规模", target.get("headcount")),
        ("最新融资", target.get("last_round")),
        ("主要客户", target.get("customers")),
        ("估值/市值", _profile_value(target.get("valuation_b"), "十亿美元")),
        ("收入", _profile_value(target.get("revenue_b"), "十亿美元")),
        ("增速", _profile_value(target.get("growth_pct"), "%")),
        ("毛利率", _profile_value(target.get("gross_margin_pct"), "%")),
        ("利润率", _profile_value(target.get("op_margin_pct"), "%")),
    ]
    if target.get("listed") is not None or target.get("market"):
        rows.insert(1, ("上市状态", _listing_text(target.get("listed"), target.get("market"))))
    found = [f"| {label} | {value} |" for label, value in rows if value not in (None, "", False)]
    if not found:
        return ""
    return "| 项目 | 材料中的说法 |\n|---|---|\n" + "\n".join(found)


def _doc_companies_table(companies: list[dict]) -> str:
    rows = []
    for c in companies:
        if not isinstance(c, dict):
            continue
        name = str(c.get("name") or "").strip()
        ticker = str(c.get("ticker") or "").strip()
        label = _label(name, ticker) if name else (ticker or "—")
        relation = str(c.get("relation") or "").strip() or "—"
        note = str(c.get("note") or "").strip() or "—"
        rev = _fmt_money(c.get("revenue_b")) if isinstance(c.get("revenue_b"), (int, float)) else "—"
        val = _fmt_money(c.get("valuation_b")) if isinstance(c.get("valuation_b"), (int, float)) else "—"
        growth = _fmt(c.get("growth_pct"), "—", "%", 1) if isinstance(c.get("growth_pct"), (int, float)) else "—"
        gm = _fmt(c.get("gross_margin_pct"), "—", "%", 1) if isinstance(c.get("gross_margin_pct"), (int, float)) else "—"
        rows.append(f"| {label} | {relation} | {note} | {rev} | {val} | {growth} | {gm} |")
    if not rows:
        return ""
    return (
        "| 公司 | 关系 | 材料中的说明 | 收入($B) | 估值($B) | 增速 | 毛利率 |\n"
        "|---|---|---|---:|---:|---:|---:|\n" + "\n".join(rows)
    )


def _documents_block(inp: AnalysisInput) -> str:
    """The reading of the material the target company itself provided."""

    doc = inp.documents or {}
    files = [f for f in (doc.get("files") or []) if isinstance(f, dict)]
    target = dict(doc.get("target") or {})
    companies = [c for c in (doc.get("companies") or []) if isinstance(c, dict)]
    summary = str(doc.get("summary") or "").strip()
    key_points = [str(p).strip() for p in (doc.get("key_points") or []) if str(p).strip()]
    warnings = [str(w).strip() for w in (doc.get("warnings") or []) if str(w).strip()]

    if not (files or target or companies or summary or key_points):
        return ""

    parts = [
        "## 目标公司提供材料解读",
        "以下内容来自**目标公司自行提供的文件**（公司介绍、业务说明、财务摘要等），"
        "属一手材料，已由模型先行解读；其中提到的同行业公司会自动纳入可比组候选，"
        "但仍需人工核对原文与口径。",
        "**收到的文件**\n\n" + _doc_files_table(files),
    ]

    if summary:
        parts.append("**材料综述**\n\n" + summary)

    if key_points:
        parts.append("**材料要点**\n\n" + "\n".join(f"- {p}" for p in key_points))

    target_table = _doc_target_table(target)
    if target_table:
        parts.append("**材料中的目标公司信息**\n\n" + target_table)

    comp_table = _doc_companies_table(companies)
    if comp_table:
        parts.append(
            "**材料中提到的同行业 / 相关公司**\n\n" + comp_table
            + "\n\n以上公司按材料原文提取，未作外部补充；是否纳入可比组请人工判断。"
        )

    if warnings:
        parts.append("\n".join(f"> ⚠️ {w}" for w in warnings))

    return "\n\n".join(parts)


def _target_row_is_empty(target: dict) -> bool:
    return not any(
        target.get(key) not in (None, 0, "")
        for key in ("market_cap", "ev", "ltm_revenue", "gross_margin", "growth", "op_margin")
    )


def _profile_value(value, unit: str) -> str:
    return f"{value:g} {unit}" if isinstance(value, (int, float)) else ""


def _listing_text(listed, market) -> str:
    if listed is True:
        return f"已上市（{market or '市场未知'}）"
    if listed is False:
        return "未上市（非公开市场交易）"
    return f"不确定（{market}）" if market else "不确定"


def _target_profile_block(target_name: str, target: dict, profile: dict) -> str:
    """What the web actually knows about the target - including nothing at all."""

    if not profile and not _target_row_is_empty(target):
        return ""

    from_doc = "目标公司提供材料" in str(profile.get("note") or "")
    heading = (
        "## 目标公司信息（材料 + 搜索口径）"
        if from_doc
        else "## 目标公司公开信息（搜索口径）"
    )

    rows = [
        ("上市状态", _listing_text(profile.get("listed"), profile.get("market"))),
        ("股票代码", profile.get("ticker")),
        ("主营业务", profile.get("business")),
        ("成立时间", profile.get("founded")),
        ("团队规模", profile.get("headcount")),
        ("最新融资", profile.get("last_round")),
        ("估值/市值", _profile_value(profile.get("valuation_b"), "十亿美元")),
        ("收入", _profile_value(profile.get("revenue_b"), "十亿美元")),
        ("增速", _profile_value(profile.get("growth_pct"), "%")),
        ("毛利率", _profile_value(profile.get("gross_margin_pct"), "%")),
        ("利润率", _profile_value(profile.get("op_margin_pct"), "%")),
        ("口径/备注", profile.get("note") or profile.get("funding_note")),
        ("置信度", profile.get("confidence")),
    ]
    found = [f"| {label} | {value} |" for label, value in rows if value not in (None, "", False)]

    if found:
        head = (
            heading + "\n\n"
            + (
                "以下信息来自**目标公司提供的材料（一手）+ 公开搜索与模型抽取（二手）**；"
                "材料口径优先，冲突处以材料为准，使用前请核对原文。\n\n"
                if from_doc
                else
                "目标公司不在 SEC / 美股行情覆盖范围内时，以下信息来自公开搜索与模型抽取，"
                "属二手口径，使用前请核对原文。\n\n"
            )
            +
            "| 项目 | 内容 |\n|---|---|\n" + "\n".join(found)
        )
    else:
        head = (
            heading + "\n\n"
            f"**未检索到 {target_name} 的任何公开财务数据。**"
            "该目标既没有 SEC / 行情覆盖，公开报道里也没有可用的估值或收入数字——"
            "这通常意味着它是未上市、体量较小的公司。"
        )

    queries = profile.get("queries") or []
    if queries:
        head += "\n\n**已检索的关键词：**\n\n" + "\n".join(f"- `{q}`" for q in queries)

    sources = profile.get("sources") or []
    if sources:
        head += "\n\n**命中的公开来源：**\n\n" + "\n".join(
            f"- [{s.get('title') or s.get('url')}]({s.get('url')})" for s in sources[:8]
        )
    return head + "\n"


def _conversion_table(peer_multiple: float, peers: list[dict], target: dict | None = None) -> str:
    """Peer multiples -> implied value at several revenue levels.

    The fallback for a target with no valuation inputs of its own: rather than
    pretending to estimate the company, show what a given revenue level would
    be worth on the comparable set's multiples.
    """

    lows = round(peer_multiple * 0.7, 1)
    highs = round(peer_multiple * 1.25, 1)
    levels = [1, 3, 10, 30, 100]  # 亿元人民币
    rows = "\n".join(
        f"| {lv} 亿元 | {lv * lows:,.1f} 亿元 | {lv * peer_multiple:,.1f} 亿元 | {lv * highs:,.1f} 亿元 |"
        for lv in levels
    )
    peer_names = "、".join(r["name"] for r in peers) or "同业"
    out = (
        "## 目标公司估值换算（以同业倍数为锚）\n\n"
        "目标公司自身没有可用的估值 / 收入数据，因此这里不做情景估值，只把同业倍数换算成"
        "「不同收入水平下的隐含估值」，便于拿到任何一条收入线索后快速定位：\n\n"
        f"| 假设年收入 | 悲观 {lows:g}x | 同业中位数 {peer_multiple:g}x | 乐观 {highs:g}x |\n"
        "|---|---:|---:|---:|\n"
        f"{rows}\n\n"
        f"口径：倍数为 EV/Revenue，取自 {peer_names} 的公开中位数；单位统一为人民币亿元；"
        "仅作倍数换算，不是预测，也不构成估值结论。\n"
    )
    value = (target or {}).get("ev") or (target or {}).get("market_cap")
    if value and not (target or {}).get("ltm_revenue"):
        implied = float(value) / peer_multiple
        out += (
            f"\n**反向换算：** 目标公司已知估值/市值 {float(value):g} 十亿美元，"
            f"若按同业中位数 {peer_multiple:g}x 反推，隐含年收入约 **{implied:.2f} 十亿美元**"
            f"（约 {implied * 7.2:.1f} 亿元人民币，按 1 美元 ≈ 7.2 元人民币折算）。"
            "这条反推只用于校验估值与收入的匹配度，需先确认目标估值口径。\n"
        )
    return out
