"""金融业 EV 倍数排除规则（不联网）。

覆盖：券商/银行不进 EV 倍数统计、非金融照常参与、金融企业 PE/PB 仍进统计、
被排除值不变成 0、报告说明与实际计算一致。
"""

from __future__ import annotations

import unittest
from dataclasses import dataclass
from typing import Optional

from comps_agent import metrics, models
from comps_agent.models import AnalysisInput, Company
from comps_agent.report import build_generic_report

CHARTS = {"valuation": "charts/valuation.svg", "rule40": "charts/rule_of_40.svg",
          "bubble": "charts/growth_valuation.svg"}


@dataclass
class CompanyWithEbitda(Company):
    """测试用：项目目前没有 EV/EBITDA，但规则要对任何 ev_* 指标生效，所以造一个。"""

    ev_ebitda: Optional[float] = None


def _company(ticker: str, *, ev: float, revenue: float, pe=None, pb=None,
             sector: str = "", group: str = "core") -> Company:
    """造一家公司：EV 与收入已知，倍数为 ev/revenue。"""

    return Company(
        ticker=ticker, name=ticker, group=group, market_cap=ev, ev=ev,
        ltm_revenue=revenue, gross_margin=0.5, growth=0.2, op_margin=0.15,
        industry="非银金融" if sector else "计算机",
        financial_sector=sector,
        ev_multiple_applicable=not sector,
        ev_exclusion_reason="" if not sector else f"金融业（{sector}）",
        pe=pe, pb=pb,
    )


class TestFinancialClassification(unittest.TestCase):
    def test_classifier_does_not_override_a_known_non_financial_industry(self) -> None:
        """行业标签说「计算机」就照它执行——哪怕业务描述里全是"证券"。"""

        # 财富趋势：证券行情交易软件商，行业=计算机，不是金融企业
        self.assertEqual(
            models.classify_financial("计算机", "财富趋势", "证券行情交易软件"), "")

    def test_bank_is_identified_without_extra_guesswork(self) -> None:
        self.assertEqual(models.classify_financial("银行", "招商银行", ""), "银行")

    def test_broker_and_insurer_get_sub_sector(self) -> None:
        self.assertEqual(models.classify_financial("非银金融", "中信证券", ""), "券商")
        self.assertEqual(models.classify_financial("非银金融", "中国人寿", ""), "保险")

    def test_unrefined_sub_sector_is_admitted_not_guessed(self) -> None:
        """源数据只给到「非银金融」，名字也看不出子行业时必须明说未细化。"""

        self.assertEqual(models.classify_financial("非银金融", "东方财富", "互联网金融信息服务"),
                         models.UNCLASSIFIED_FINANCIAL)

    def test_name_fallback_only_when_industry_missing(self) -> None:
        self.assertEqual(models.classify_financial("", "招商银行", ""), "银行")
        # 没有行业标签、名字也不像金融企业 → 不猜
        self.assertEqual(models.classify_financial("", "科大讯飞", "AI 与金融行业客户"), "")


class TestEvMedianExclusion(unittest.TestCase):
    def _mixed_group(self) -> list[Company]:
        # 两家非金融：EV/Rev = 4.0 / 6.0；一家券商：EV/Rev = 0.5（很低，若参与会拉低中位数）
        return [
            _company("SOFT1", ev=40.0, revenue=10.0),
            _company("SOFT2", ev=60.0, revenue=10.0),
            _company("BROKER", ev=5.0, revenue=10.0, sector="券商", pe=12.0, pb=1.1),
        ]

    def test_broker_excluded_from_ev_revenue_median(self) -> None:
        group = self._mixed_group()
        # 只算两家非金融 → (4.0 + 6.0) / 2 = 5.0；若把券商算进去会是 4.0
        self.assertEqual(metrics.median_by_group(group, "ev_revenue"), 5.0)

    def test_bank_excluded_from_ev_ebitda_median(self) -> None:
        non_fin = CompanyWithEbitda(**vars(_company("SOFT1", ev=40.0, revenue=10.0)),
                                    ev_ebitda=8.0)
        other = CompanyWithEbitda(**vars(_company("SOFT2", ev=60.0, revenue=10.0)),
                                  ev_ebitda=12.0)
        bank = CompanyWithEbitda(**vars(_company("BANK", ev=8.0, revenue=10.0, sector="银行")),
                                 ev_ebitda=1.0)
        self.assertEqual(metrics.median_by_group([non_fin, other, bank], "ev_ebitda"), 10.0)
        # 规则是按 ev_ 前缀走的，所以新增 EV 指标不用改代码
        self.assertTrue(metrics.is_ev_multiple("ev_ebitda"))
        self.assertFalse(metrics.is_ev_multiple("rule_of_40"))

    def test_non_financial_companies_keep_participating(self) -> None:
        group = self._mixed_group()
        # EV/GP = 40/5=8.0 与 60/5=12.0 → 中位数 10.0（券商不参与）
        self.assertEqual(metrics.median_by_group(group, "ev_gross_profit"), 10.0)

    def test_excluded_values_are_not_treated_as_zero(self) -> None:
        """券商 EV/Rev 只有 0.5；若被当成 0 或直接参与，中位数都会被拉歪。"""

        group = self._mixed_group()
        with_broker = metrics.median_of([4.0, 6.0, 0.5])
        as_zero = metrics.median_of([4.0, 6.0, 0.0])
        self.assertEqual(metrics.median_by_group(group, "ev_revenue"), 5.0)
        self.assertNotEqual(metrics.median_by_group(group, "ev_revenue"), with_broker)
        self.assertNotEqual(metrics.median_by_group(group, "ev_revenue"), as_zero)
        # 缺失值同样不进样本
        self.assertEqual(metrics.median_of([4.0, None, 6.0]), 5.0)
        self.assertIsNone(metrics.median_of([None, None]))

    def test_financial_pe_pb_still_counted(self) -> None:
        group = [
            _company("SOFT1", ev=40.0, revenue=10.0, pe=30.0, pb=5.0),
            _company("BROKER", ev=5.0, revenue=10.0, sector="券商", pe=10.0, pb=1.0),
        ]
        stat = metrics._stat(group, "pe")  # noqa: SLF001
        self.assertEqual(stat["n"], 2)                      # 券商照常计入 PE 样本
        self.assertEqual(stat["median"], 20.0)
        self.assertEqual(metrics._stat(group, "pb")["median"], 3.0)  # noqa: SLF001
        # Rule of 40 不含 EV，券商照常参与
        self.assertIsNotNone(metrics.median_by_group(group, "rule_of_40"))


class TestComputeMetricsAndReport(unittest.TestCase):
    def _input(self) -> AnalysisInput:
        return AnalysisInput(
            companies=[
                _company("SOFT1", ev=40.0, revenue=10.0, pe=30.0, pb=5.0),
                _company("SOFT2", ev=60.0, revenue=10.0, pe=40.0, pb=4.0),
                _company("BROKER", ev=5.0, revenue=10.0, sector="券商", pe=12.0, pb=1.1),
            ],
            target_ticker="SOFT1",
        )

    def test_core_median_ignores_financial_company(self) -> None:
        result = metrics.compute_metrics(self._input())
        self.assertEqual(result["core_median"]["ev_revenue"], 5.0)
        self.assertEqual(len(result["ev_excluded"]), 1)
        self.assertEqual(result["ev_excluded"][0]["name"], "BROKER")
        self.assertEqual(result["ev_excluded"][0]["financial_sector"], "券商")
        # 原始 EV 保留下来供审计/展示
        self.assertEqual(result["ev_excluded"][0]["ev"], 5.0)

    def test_raw_values_kept_for_excluded_company(self) -> None:
        result = metrics.compute_metrics(self._input())
        row = next(r for r in result["rows"] if r["ticker"] == "BROKER")
        self.assertFalse(row["ev_multiple_applicable"])
        self.assertTrue(row["ev_exclusion_reason"])
        self.assertEqual(row["ev"], 5.0)              # 没被删掉
        self.assertEqual(row["ev_revenue"], 0.5)      # 照算，只是不进统计
        # PE/PB 与其它财务字段也都在
        self.assertEqual(row["pe"], 12.0)
        self.assertEqual(row["ltm_revenue"], 10.0)

    def test_report_explanation_matches_computed_result(self) -> None:
        inp = self._input()
        result = metrics.compute_metrics(inp)
        report = build_generic_report(inp, result, [], CHARTS)
        excluded = result["ev_excluded"]

        self.assertIn("估值口径说明", report)
        for item in excluded:
            self.assertIn(item["name"], report)          # 点名列出
            self.assertIn(item["financial_sector"], report)
        self.assertIn(f"排除了 {len(excluded)} 家金融企业", report)
        # PE 样本量必须和实际算出来的一致（3 家里都有 PE → 3/3）
        stat = result["pe_stat"]
        self.assertIn(f"样本 {stat['n']}/{stat['total']} 家", report)
        # 表里 EV 倍数带排除标记
        self.assertIn("†", report)

    def test_report_says_so_when_no_financial_company(self) -> None:
        inp = AnalysisInput(companies=[_company("SOFT1", ev=40.0, revenue=10.0)],
                            target_ticker="SOFT1")
        result = metrics.compute_metrics(inp)
        report = build_generic_report(inp, result, [], CHARTS)
        self.assertIn("未识别出金融企业", report)
        self.assertNotIn("†", report)

    def test_growth_adjusted_ranking_drops_financial_companies(self) -> None:
        """增长调整倍数也是 EV 派生（EV/Rev ÷ 增速），同样不该给金融企业排名。"""

        inp = self._input()
        result = metrics.compute_metrics(inp)
        report = build_generic_report(inp, result, [], CHARTS)
        line = next(ln for ln in report.splitlines() if "SOFT1 0." in ln)
        self.assertIn("SOFT1", line)
        self.assertNotIn("BROKER 0.", line)          # 券商不出现在排名里
        self.assertIn("BROKER 为金融企业", line)      # 但要说明它为什么不在


if __name__ == "__main__":
    unittest.main()
