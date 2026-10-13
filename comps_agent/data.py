"""Bundled sample dataset for the SNOW comps run.

This module doubles as the ``DataSource`` interface. In production you would
replace ``build_sample_input`` with adapters that call a market-data API and a
fundamentals API (see ``DataSource`` protocol below). The sample numbers are
reconstructed from the reference report so the agent runs offline and its
output can be audited against that report.
"""

from __future__ import annotations

from typing import Protocol

from .models import AnalysisInput, Company, PrivateBenchmark, Scenario


class DataSource(Protocol):
    """Pluggable data provider interface."""

    def load(self) -> AnalysisInput:
        ...


def build_sample_input() -> AnalysisInput:
    companies = [
        Company(
            ticker="SNOW",
            name="Snowflake",
            group="core",
            market_cap=118.4,
            ev=118.8,
            ltm_revenue=5.435,
            gross_margin=0.670,
            growth=0.351,
            op_margin=0.153,
        ),
        Company(
            ticker="MDB",
            name="MongoDB",
            group="core",
            market_cap=28.3,
            ev=27.4,
            ltm_revenue=2.78,
            gross_margin=0.735,
            growth=0.305,
            op_margin=0.240,
            est_gross_margin=True,
        ),
        Company(
            ticker="ESTC",
            name="Elastic",
            group="core",
            market_cap=9.7,
            ev=8.8,
            ltm_revenue=1.76,
            gross_margin=0.765,
            growth=0.151,
            op_margin=0.162,
            est_gross_margin=True,
        ),
        Company(
            ticker="TDC",
            name="Teradata",
            group="core",
            market_cap=2.7,
            ev=2.4,
            ltm_revenue=1.69,
            gross_margin=0.608,
            growth=0.005,
            op_margin=0.215,
        ),
        Company(
            ticker="DDOG",
            name="Datadog",
            group="adjacent",
            market_cap=99.5,
            ev=95.8,
            ltm_revenue=4.00,
            gross_margin=0.786,
            growth=0.356,
            op_margin=0.230,
        ),
        Company(
            ticker="NET",
            name="Cloudflare",
            group="adjacent",
            market_cap=123.9,
            ev=124.8,
            ltm_revenue=2.54,
            gross_margin=0.726,
            growth=0.360,
            op_margin=0.138,
        ),
        Company(
            ticker="PLTR",
            name="Palantir",
            group="adjacent",
            market_cap=450.0,
            ev=440.8,
            ltm_revenue=6.16,
            gross_margin=0.800,
            growth=0.930,
            op_margin=0.620,
            est_gross_margin=True,
            notes="极端值",
        ),
        Company(
            ticker="DBX-PRIV",
            name="Databricks",
            group="private",
            market_cap=190.0,
            ev=None,
            ltm_revenue=7.0,
            gross_margin=None,
            growth=0.80,
            op_margin=None,
            notes="一级市场投后估值，非市值/EV 口径",
        ),
    ]

    private_benchmarks = [
        PrivateBenchmark(
            label="IBM 收购 Confluent（CFLT）",
            business="实时数据流（Apache Kafka 商业化），流处理 + Flink 云服务",
            value="约 116 亿美元（31 美元/股 · 全现金）",
            multiple=10.0,
            revenue=None,
            growth="约 20%",
            deal="2025-12-07 公告，2026-03-17 完成",
        ),
        PrivateBenchmark(
            label="Salesforce 收购 Informatica（INFA）",
            business="数据集成、主数据管理与治理（数据目录 / 血缘）",
            value="约 80 亿美元（股权价值）",
            multiple=5.0,
            revenue=None,
            growth="低个位数～中个位数",
            deal="2025-05-28 公告，2025-11-18 完成",
        ),
        PrivateBenchmark(
            label="Databricks 一级市场融资",
            business="Lakehouse（数据工程 + SQL + AI 训练/推理）",
            value="投后估值 1,900 亿美元（50 亿美元融资，2026-08-13）",
            multiple=27.0,
            revenue="年化收入 70 亿美元+",
            growth=">80%",
            deal="2026-08-13",
        ),
    ]

    scenarios = [
        Scenario(
            name="悲观 · 增长失速",
            multiple=15.0,
            rationale="FY27 产品收入增速从 36% 回落至 20% 区间，估值向 Datadog / MongoDB 之间的增长调整倍数收敛（EV/Rev ÷ 增速 ≈ 0.45）",
        ),
        Scenario(
            name="中性 · 增速温和回落",
            multiple=19.0,
            rationale="增速降至 25%–30%，倍数维持在当前 forward 口径附近",
        ),
        Scenario(
            name="当前定价",
            multiple=21.9,
            rationale="市场已定价「连续三季加速 + AI 收入上台阶 + FY27 指引上调」",
        ),
        Scenario(
            name="乐观 · 对标 Databricks",
            multiple=27.0,
            rationale="AI 变现持续超预期，增速重回 40% 以上，倍数向 Databricks 私募估值倍数（27x）靠拢",
        ),
    ]

    return AnalysisInput(
        companies=companies,
        private_benchmarks=private_benchmarks,
        scenarios=scenarios,
        target_ticker="SNOW",
        shares_outstanding=0.35246,
        net_debt=0.41,
        reference_price=335.88,
    )


class SampleDataSource:
    """Default offline data source."""

    def load(self) -> AnalysisInput:
        return build_sample_input()
