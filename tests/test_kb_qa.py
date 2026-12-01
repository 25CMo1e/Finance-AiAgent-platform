"""知识库问答（kb_qa）测试：检索 → 引用 → 生成/降级。

不发任何真实网络请求：需要"模型不可用/被拦截"的场景一律打桩。
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from comps_agent import embedding, kb, kb_qa, llm

from . import kb_corpus

VECTOR_READY, VECTOR_REASON = embedding.available()
needs_vector = unittest.skipUnless(VECTOR_READY, f"本地向量不可用：{VECTOR_REASON}")


class KbQaCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = Path(tempfile.mkdtemp(prefix="kb-qa-"))
        cls.files = kb_corpus.materialize(cls.tmp / "corpus")
        cls.kb_dir = cls.tmp / "kb"          # 知识库根目录（下面按分类分开存）
        office = kb.ensure_project(cls.kb_dir, "office-demo")
        kb.index([str(cls.files["2025年报摘要.md"]), str(cls.files["风控审核意见.docx"])],
                 kb_dir=office)
        other = kb.ensure_project(cls.kb_dir, "投后-其他")
        kb.index([str(cls.files["其他项目_投后底稿.md"])], kb_dir=other)

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.tmp, ignore_errors=True)


class TestRetrievalAndCitations(KbQaCase):
    def test_excerpt_mode_returns_original_text_with_sources(self) -> None:
        """关掉模型时：只返回原文片段，并要求带来源，不许编结论。"""

        out = kb_qa.ask("应收账款周转天数", kb_dir=self.kb_dir, top_k=3, use_llm=False)
        self.assertEqual(out["answer_source"], "excerpts")
        self.assertTrue(out["citations"], "必须带引用")
        self.assertIn("没有生成结论", out["answer"])
        for cite in out["citations"]:
            self.assertTrue(cite["source"])
            self.assertTrue(cite["text"])
            self.assertIsInstance(cite["index"], int)
        self.assertEqual([c["index"] for c in out["citations"]],
                         list(range(1, len(out["citations"]) + 1)))

    def test_empty_question_is_reported(self) -> None:
        out = kb_qa.ask("   ", kb_dir=self.kb_dir)
        self.assertEqual(out["answer_source"], "none")
        self.assertIn("请输入问题", out["answer"])

    def test_no_hits_is_explicit_not_fabricated(self) -> None:
        out = kb_qa.ask("量子计算芯片的量产良率是多少", kb_dir=self.kb_dir, top_k=3,
                        retrieval="bm25", use_llm=True)
        if out["hits"] == 0:
            self.assertEqual(out["answer_source"], "none")
            self.assertIn("没有检索到", out["answer"])
            self.assertEqual(out["citations"], [])

    def test_context_is_numbered(self) -> None:
        hits = [
            {"source": "甲.md", "section": "经营", "text": "营业收入 12 万元", "path": "/x/甲.md"},
            {"source": "乙.md", "section": "", "text": "应收账款 5 万元", "path": "/x/乙.md"},
        ]
        context, citations = kb_qa.build_context(hits)
        self.assertIn("[1] 来源：甲.md（经营）", context)
        self.assertIn("[2] 来源：乙.md", context)
        self.assertEqual([c["index"] for c in citations], [1, 2])

    def test_question_profile_controls_retrieval_budget(self) -> None:
        compare = kb_qa.classify_question(
            "aa在24年12月和25年6月30的报表数据如何变化")
        fact = kb_qa.classify_question("2025年6月货币资金是多少")

        self.assertEqual(compare["profile"], "compare")
        self.assertEqual(compare["periods"], ["2024-12", "2025-06-30"])
        self.assertGreater(compare["context_chars"], fact["context_chars"])
        self.assertEqual(fact["profile"], "fact")

    def test_context_stops_at_character_budget(self) -> None:
        hits = [
            {"source": "甲.md", "section": "", "text": "甲" * 80, "path": "/x/甲.md"},
            {"source": "乙.md", "section": "", "text": "乙" * 80, "path": "/x/乙.md"},
            {"source": "丙.md", "section": "", "text": "丙" * 80, "path": "/x/丙.md"},
        ]
        context, citations = kb_qa.build_context(hits, max_chars=220)

        self.assertEqual(len(citations), 2)
        self.assertLessEqual(len(context), 220)
        self.assertEqual([c["index"] for c in citations], [1, 2])

    def test_structured_answer_html_keeps_markdown_and_citation_links(self) -> None:
        citations = [{
            "index": 1,
            "source": "财务表.xlsx",
            "section": "资产负债表",
            "project": "aa",
        }]
        rendered = kb_qa.render_answer_html(
            "## 结论\n\n- 货币资金增加 [1]。\n\n## 关注点\n\n- 数据来自单期报表。", citations)

        self.assertIn("<h2 id=\"结论\">结论</h2>", rendered)
        self.assertIn("<ul>", rendered)
        self.assertIn('class="cite"', rendered)
        self.assertIn("财务表.xlsx", rendered)

    def test_scope_limits_search_to_one_knowledge_base(self) -> None:
        out = kb_qa.ask("应收账款周转天数", kb_dir=self.kb_dir, top_k=5,
                        scope="投后-其他", use_llm=False)
        self.assertTrue(out["citations"])
        self.assertEqual({cite["project"] for cite in out["citations"]}, {"投后-其他"})
        office = kb_qa.ask("应收账款周转天数", kb_dir=self.kb_dir, top_k=5,
                           scope="office-demo", use_llm=False)
        self.assertTrue(office["citations"])
        self.assertEqual({cite["project"] for cite in office["citations"]}, {"office-demo"})

    def test_unknown_scope_is_reported_not_silently_global(self) -> None:
        out = kb_qa.ask("应收账款周转天数", kb_dir=self.kb_dir, top_k=5,
                        scope="不存在的分类", use_llm=False)
        self.assertEqual(out["hits"], 0)
        self.assertEqual(out["answer_source"], "none")
        self.assertTrue(any("分类" in w for w in out["warnings"]))


class TestComparisonCoverage(unittest.TestCase):
    @staticmethod
    def _citation(index: int, period: str, report_type: str,
                  metrics: list[tuple[str, str, str]]) -> dict:
        body = " | ".join(
            f"项目={metric} | {value_key}={value}"
            for metric, value_key, value in metrics
        )
        return {
            "index": index,
            "text": (
                f"表=测试表 报表类型={report_type} 报表日期={period} "
                f"页签=表格1 行={index + 2} {body}"
            ),
        }

    def test_no_fixed_key_field_list_all_metrics_are_comparable(self) -> None:
        citations = [
            self._citation(1, "2024-12-31", "资产负债表", [
                ("货币资金", "期末余额", "100"),
                ("应收票据", "期末余额", "20"),
                ("预付款项", "期末余额", "30"),
            ]),
            self._citation(2, "2025-06-30", "资产负债表", [
                ("货币资金", "期末余额", "1000"),
                ("应收票据", "期末余额", "50"),
                ("预付款项", "期末余额", "60"),
            ]),
        ]

        comparison = kb_qa.build_comparison(
            citations, ["2024-12-31", "2025-06-30"])

        self.assertEqual(comparison["counts"]["key"], 3)
        self.assertEqual(comparison["counts"]["all"], 3)
        self.assertEqual(
            [row["metric"] for row in comparison["groups"][0]["rows"]],
            ["货币资金", "应收票据", "预付款项"],
        )
        self.assertEqual(
            [row["metric"] for row in comparison["all_groups"][0]["rows"]],
            ["货币资金", "应收票据", "预付款项"],
        )

    def test_question_named_metrics_are_promoted_to_the_default_table(self) -> None:
        citations = [
            self._citation(1, "2024-12-31", "资产负债表", [
                ("货币资金", "期末余额", "100"),
                ("应收票据", "期末余额", "20"),
            ]),
            self._citation(2, "2025-06-30", "资产负债表", [
                ("货币资金", "期末余额", "1000"),
                ("应收票据", "期末余额", "50"),
            ]),
        ]

        comparison = kb_qa.build_comparison(
            citations, ["2024-12-31", "2025-06-30"],
            question="货币资金和应收票据如何变化")

        rows = comparison["groups"][0]["rows"]
        self.assertEqual([row["metric"] for row in rows], ["货币资金", "应收票据"])
        self.assertTrue(rows[1]["requested"])
        self.assertTrue(rows[1]["key"])

    def test_requested_metric_layout_variants_are_displayed_once(self) -> None:
        citations = [
            self._citation(1, "2024-12-31", "利润表", [
                ("四、净利润 （净亏损以 “- ” 号填列）", "本年累计", "100"),
            ]),
            self._citation(2, "2025-06-30", "利润表", [
                ("四、净利润 （净亏损以“-”号填列）", "本年累计", "200"),
            ]),
        ]

        comparison = kb_qa.build_comparison(
            citations, ["2024-12-31", "2025-06-30"], question="净利润是多少")

        self.assertEqual(len(comparison["requested_metrics"]), 1)
        self.assertEqual(comparison["requested_metrics"][0],
                         "四、净利润 （净亏损以“-”号填列）")

    def test_rows_align_by_statement_row_number_not_hardcoded_aliases(self) -> None:
        citations = [
            {
                "index": 1,
                "text": (
                    "表=测试表 报表类型=资产负债表 报表日期=2024-12-31 "
                    "页签=表格1 行=2 项目=资产合计 | 行次=10 | 期末余额=100"
                ),
            },
            {
                "index": 2,
                "text": (
                    "表=测试表 报表类型=资产负债表 报表日期=2025-06-30 "
                    "页签=表格1 行=2 项目=资产总计 | 行次=10 | 期末余额=125"
                ),
            },
        ]

        comparison = kb_qa.build_comparison(
            citations, ["2024-12-31", "2025-06-30"])

        rows = comparison["groups"][0]["rows"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["metric"], "资产合计")
        self.assertEqual(rows[0]["delta_display"], "+25.00")

    def test_value_column_follows_the_header_named_in_the_question(self) -> None:
        citations = [
            {
                "index": 1,
                "text": (
                    "表=测试表 报表类型=利润表 报表日期=2024-12-31 页签=表格1 "
                    "行=2 项目=营业收入 | 行次=1 | 本期金额=100 | 本年累计=300"
                ),
            },
            {
                "index": 2,
                "text": (
                    "表=测试表 报表类型=利润表 报表日期=2025-06-30 页签=表格1 "
                    "行=2 项目=营业收入 | 行次=1 | 本期金额=120 | 本年累计=360"
                ),
            },
        ]

        comparison = kb_qa.build_comparison(
            citations, ["2024-12-31", "2025-06-30"],
            question="本年累计营业收入如何变化")

        group = comparison["groups"][0]
        self.assertEqual(group["basis"], "本年累计")
        self.assertEqual(
            [value["display"] for value in group["rows"][0]["values"]],
            ["300", "360"],
        )

    def test_profit_comparison_defaults_to_cumulative_amount(self) -> None:
        citations = [
            {
                "index": 1,
                "text": (
                    "表=测试表 报表类型=利润表 报表日期=2024-12-31 页签=表格2 "
                    "行=2 项目=营业收入 | 行次=1 | 本期金额=100 | 本年累计=300"
                ),
            },
            {
                "index": 2,
                "text": (
                    "表=测试表 报表类型=利润表 报表日期=2025-06-30 页签=表格2 "
                    "行=2 项目=营业收入 | 行次=1 | 本期金额=120 | 本年累计=360"
                ),
            },
        ]

        comparison = kb_qa.build_comparison(
            citations, ["2024-12-31", "2025-06-30"],
            question="营业收入如何变化")

        group = comparison["groups"][0]
        self.assertEqual(group["basis"], "本年累计")
        self.assertEqual(
            [value["display"] for value in group["rows"][0]["values"]],
            ["300", "360"],
        )

    def test_named_metric_excludes_unrelated_statements(self) -> None:
        citations = []
        for index, (period, cash, revenue, cost) in enumerate([
                ("2024-06-30", "80", "100", "60"),
                ("2024-12-31", "90", "200", "120"),
                ("2025-06-30", "100", "300", "150"),
        ], start=1):
            citations.append(self._citation(
                2 * index - 1, period, "资产负债表", [
                    ("货币资金", "期末余额", cash),
                ]))
            citations.append(self._citation(
                2 * index, period, "利润表", [
                    ("营业收入", "本年累计", revenue),
                    ("营业成本", "本年累计", cost),
                ]))

        comparison = kb_qa.build_comparison(
            citations, ["2024-06", "2024-12", "2025-06"],
            question="三期营业收入如何变化")

        self.assertEqual(
            [group["report_type"] for group in comparison["groups"]], ["利润表"])
        self.assertEqual(
            [row["metric"] for row in comparison["groups"][0]["rows"]],
            ["营业收入"],
        )
        self.assertEqual(
            {group["report_type"] for group in comparison["all_groups"]},
            {"资产负债表", "利润表"},
        )

    def test_parallel_balance_sheet_halves_are_separate_metrics(self) -> None:
        citations = [
            {
                "index": 1,
                "text": (
                    "表=测试表 报表类型=资产负债表 报表日期=2024-12-31 页签=表格1 "
                    "行=3 项目=货币资金 | 行次=1 | 期末余额=100 | 期初余额=90 "
                    "| 项目_2=短期借款 | 行次_2=32 | 期末余额_2=20 | 期初余额_2=15"
                ),
            },
            {
                "index": 2,
                "text": (
                    "表=测试表 报表类型=资产负债表 报表日期=2025-06-30 页签=表格1 "
                    "行=3 项目=货币资金 | 行次=1 | 期末余额=150 | 期初余额=100 "
                    "| 项目_2=短期借款 | 行次_2=32 | 期末余额_2=30 | 期初余额_2=20"
                ),
            },
        ]

        comparison = kb_qa.build_comparison(
            citations, ["2024-12-31", "2025-06-30"],
            question="货币资金和短期借款如何变化")

        rows = comparison["groups"][0]["rows"]
        self.assertEqual(
            [row["metric"] for row in rows], ["货币资金", "短期借款"])
        self.assertEqual(
            [[value["display"] for value in row["values"]] for row in rows],
            [["100", "150"], ["20", "30"]],
        )

    def test_single_period_fact_keeps_every_value_column(self) -> None:
        citations = [{
            "index": 1,
            "text": (
                "表=测试表 报表类型=利润表 报表日期=2024-12-31 页签=表格2 "
                "行=2 项目=营业收入 | 行次=1 | 本期金额=100 | 本年累计=300"
            ),
        }]

        fact = kb_qa.build_fact(
            citations, ["2024-12-31"], question="2024年营业收入是多少")

        self.assertTrue(fact["available"])
        self.assertEqual(fact["rows"][0]["metric"], "营业收入")
        self.assertEqual(
            [value[0] for value in fact["rows"][0]["values"]],
            ["本期金额", "本年累计"],
        )
        self.assertIn("本期金额 100", fact["markdown"])
        self.assertIn("本年累计 300", fact["markdown"])

    def test_year_only_fact_prefers_year_end(self) -> None:
        citations = [
            {
                "index": 1,
                "text": (
                    "表=测试表 报表类型=利润表 报表日期=2024-06-30 页签=表格2 "
                    "行=2 项目=营业收入 | 行次=1 | 本年累计=100"
                ),
            },
            {
                "index": 2,
                "text": (
                    "表=测试表 报表类型=利润表 报表日期=2024-12-31 页签=表格2 "
                    "行=2 项目=营业收入 | 行次=1 | 本年累计=300"
                ),
            },
        ]

        fact = kb_qa.build_fact(
            citations, ["2024"], question="2024年营业收入是多少")

        self.assertEqual(fact["periods"], ["2024-12-31"])
        self.assertEqual(fact["rows"][0]["values"], [("本年累计", "300")])

    def test_profit_metrics_do_not_align_by_stale_row_numbers(self) -> None:
        citations = [
            {
                "index": 1,
                "text": (
                    "表=测试表 报表类型=利润表 报表日期=2024-06-30 页签=表格2 "
                    "行=22 项目=四、净利润 | 行次=17 | 本年累计=-100 "
                    "| 项目_2=（二）稀释每股收益 | 行次_2=20 | 本年累计_2=-999"
                ),
            },
            {
                "index": 2,
                "text": (
                    "表=测试表 报表类型=利润表 报表日期=2025-06-30 页签=表格2 "
                    "行=24 项目=四、净利润 | 行次=20 | 本年累计=-300"
                ),
            },
        ]

        comparison = kb_qa.build_comparison(
            citations, ["2024-06", "2025-06"], question="净利润如何变化")

        rows = comparison["groups"][0]["rows"]
        self.assertEqual([row["metric"] for row in rows], ["四、净利润"])
        self.assertEqual(
            [value["display"] for value in rows[0]["values"]],
            ["-100", "-300"],
        )

    def test_missing_value_is_not_treated_as_zero_in_comparison(self) -> None:
        citations = [
            self._citation(1, "2024-06-30", "资产负债表", [
                ("短期借款", "期末余额", "0.00"),
                ("货币资金", "期末余额", "100"),
            ]),
            self._citation(2, "2024-12-31", "资产负债表", [
                ("短期借款", "期末余额", kb._MISSING_MARK),
                ("货币资金", "期末余额", "120"),
            ]),
            self._citation(3, "2025-06-30", "资产负债表", [
                ("短期借款", "期末余额", "0.00"),
                ("货币资金", "期末余额", "150"),
            ]),
        ]

        comparison = kb_qa.build_comparison(
            citations, ["2024-06-30", "2024-12-31", "2025-06-30"],
            question="短期借款如何变化")

        row = next(
            item for item in comparison["groups"][0]["rows"]
            if item["metric"] == "短期借款")
        self.assertEqual(
            [value["display"] for value in row["values"]],
            ["0.00", "缺失（非0）", "0.00"],
        )
        self.assertEqual(
            [value["value"] for value in row["values"]],
            [0.0, None, 0.0],
        )
        self.assertTrue(row["values"][1]["missing"])
        self.assertIsNone(row["changes"][0]["delta_value"])
        self.assertIsNone(row["changes"][1]["delta_value"])
        self.assertIn("缺失", row["changes"][0]["delta_display"])
        self.assertIn("缺失", row["delta_display"])
        self.assertIn("| 短期借款 | 0.00 | 缺失（非0） | 0.00", comparison["markdown"])
        self.assertNotIn("| 短期借款 | 0.00 | 0.00 | 0.00", comparison["markdown"])
        self.assertFalse(any(
            "短期借款" in chart["svg"] for chart in comparison["charts"]))

    def test_dash_value_is_zero_in_comparison(self) -> None:
        citations = [
            self._citation(1, "2024-06-30", "资产负债表", [
                ("短期借款", "期末余额", "—"),
            ]),
            self._citation(2, "2024-12-31", "资产负债表", [
                ("短期借款", "期末余额", "—"),
            ]),
            self._citation(3, "2025-06-30", "资产负债表", [
                ("短期借款", "期末余额", "—"),
            ]),
        ]

        comparison = kb_qa.build_comparison(
            citations, ["2024-06-30", "2024-12-31", "2025-06-30"],
            question="短期借款如何变化")

        row = next(
            item for item in comparison["groups"][0]["rows"]
            if item["metric"] == "短期借款")
        self.assertEqual(
            [value["display"] for value in row["values"]],
            ["0.00", "0.00", "0.00"],
        )
        self.assertEqual(
            [value["value"] for value in row["values"]],
            [0.0, 0.0, 0.0],
        )
        self.assertFalse(row["missing"])
        self.assertEqual(
            [change["delta_display"] for change in row["changes"]],
            ["+0.00", "+0.00"],
        )
        self.assertEqual(
            [change["pct_display"] for change in row["changes"]],
            ["—", "—"],
        )
        self.assertIn("| 短期借款 | 0.00 | 0.00 | 0.00", comparison["markdown"])

    def test_unregistered_metric_label_is_preserved_without_alias_table(self) -> None:
        citations = [
            self._citation(1, "2024-12-31", "现金流量表", [
                ("现金净增加额", "本期金额", "10"),
            ]),
            self._citation(2, "2025-06-30", "现金流量表", [
                ("现金净增加额", "本期金额", "25"),
            ]),
        ]

        comparison = kb_qa.build_comparison(
            citations, ["2024-12-31", "2025-06-30"])

        row = comparison["groups"][0]["rows"][0]
        self.assertEqual(row["metric"], "现金净增加额")
        self.assertEqual(row["delta_display"], "+15.00")

    def test_all_requested_periods_are_compared_and_covered(self) -> None:
        citations = [
            self._citation(1, "2024-06-30", "资产负债表", [
                ("货币资金", "期末余额", "100"),
                ("应收账款", "期末余额", "20"),
                ("仅两期科目", "期末余额", "9"),
            ]),
            self._citation(2, "2024-12-31", "资产负债表", [
                ("货币资金", "期末余额", "120"),
                ("应收账款", "期末余额", "30"),
                ("仅两期科目", "期末余额", "10"),
            ]),
            self._citation(3, "2025-06-30", "资产负债表", [
                ("货币资金", "期末余额", "150"),
                ("应收账款", "期末余额", "45"),
            ]),
        ]

        comparison = kb_qa.build_comparison(
            citations, ["2024-06", "2024-12", "2025-06-30"])

        self.assertEqual(
            comparison["periods"],
            ["2024-06-30", "2024-12-31", "2025-06-30"],
        )
        self.assertEqual(
            list(comparison["coverage"]),
            ["2024-06-30", "2024-12-31", "2025-06-30"],
        )
        row = comparison["groups"][0]["rows"][0]
        self.assertEqual(
            [value["display"] for value in row["values"]],
            ["100", "120", "150"],
        )
        self.assertEqual(
            [change["delta_display"] for change in row["changes"]],
            ["+20.00", "+30.00"],
        )
        self.assertEqual(
            [change["pct_display"] for change in row["changes"]],
            ["+20.00%", "+25.00%"],
        )
        metrics = [item["metric"] for item in comparison["all_groups"][0]["rows"]]
        self.assertEqual(metrics, ["货币资金", "应收账款"])
        self.assertNotIn("仅两期科目", metrics)

        markdown = comparison["markdown"]
        self.assertIn("2024-06-30 | 2024-12-31 | 2025-06-30", markdown)
        self.assertIn("2024-06-30→2024-12-31 变化额", markdown)
        self.assertIn("2024-12-31→2025-06-30 变化额", markdown)
        self.assertIn("100 | 120 | 150", markdown)
        self.assertIn("+20.00", markdown)
        self.assertIn("+30.00", markdown)
        self.assertIn("覆盖情况：2024-06-30: 资产负债表；"
                      "2024-12-31: 资产负债表；2025-06-30: 资产负债表", markdown)

        chart = comparison["charts"][0]["svg"]
        self.assertIn("2024-06-30", chart)
        self.assertIn("2024-12-31", chart)
        self.assertIn("2025-06-30", chart)

    def test_cumulative_report_note_mentions_every_period(self) -> None:
        citations = [
            self._citation(index, period, "利润表", [
                ("营业收入", "本年累计", value),
            ])
            for index, (period, value) in enumerate([
                ("2024-06-30", "100"),
                ("2024-12-31", "220"),
                ("2025-06-30", "130"),
            ], start=1)
        ]

        comparison = kb_qa.build_comparison(
            citations, ["2024-06", "2024-12", "2025-06-30"])

        note = comparison["groups"][0]["note"]
        self.assertIn("2024-06-30、2024-12-31、2025-06-30", note)
        self.assertIn("期间累计口径", note)
        self.assertIn("不能直接当作同口径同比", note)


class TestGenerationFallbacks(KbQaCase):
    def test_missing_api_key_falls_back_to_excerpts(self) -> None:
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "", "OPENAI_API_KEY": ""}):
            out = kb_qa.ask("应收账款", kb_dir=self.kb_dir, top_k=3, use_llm=True)
        self.assertEqual(out["answer_source"], "excerpts")
        self.assertIn("未配置模型", out["answer"])

    def test_llm_answer_uses_citations(self) -> None:
        """模型可用时：把编号后的上下文交给模型，并保留引用列表。"""

        captured = {}

        def fake_answer(question, context, **kwargs):
            captured["question"] = question
            captured["context"] = context
            captured["scope"] = kwargs
            return "2025 年营业收入 12,480 万元 [1]。"

        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "sk-test"}), \
             mock.patch.object(llm, "answer_from_context", side_effect=fake_answer):
            out = kb_qa.ask("2025 年营业收入", kb_dir=self.kb_dir, top_k=3, use_llm=True)
        self.assertEqual(out["answer_source"], "llm")
        self.assertIn("[1]", out["answer"])
        self.assertIn("[1] 来源：", captured["context"], "上下文必须按编号给出")
        self.assertIn("2025", captured["question"])
        self.assertTrue(out["citations"], "即使由模型生成，也必须保留引用列表")
        self.assertTrue(out["llm"]["used"])

    def test_configured_model_empty_response_is_reported_accurately(self) -> None:
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "sk-test"}), \
             mock.patch.object(llm, "answer_from_context", return_value=""):
            out = kb_qa.ask("应收账款", kb_dir=self.kb_dir, top_k=3, use_llm=True)
        self.assertEqual(out["answer_source"], "excerpts")
        self.assertIn("模型未返回内容", out["answer"])
        self.assertNotIn("未配置模型 API Key", out["answer"])
        self.assertFalse(out["llm"]["used"])

    def test_fallback_lists_only_key_excerpts_and_points_to_full_sources(self) -> None:
        citations = [{
            "index": index,
            "source": f"报表{index}.xlsx",
            "section": "资产负债表",
            "project": "aa",
            "snippet": f"第 {index} 条原文",
        } for index in range(1, 9)]

        answer = kb_qa._fallback_answer(citations, "模型未返回内容")

        self.assertIn("模型侧没有生成结论", answer)
        self.assertIn("[5]", answer)
        self.assertNotIn("[6]", answer)
        self.assertIn("仅列前 5 条", answer)
        self.assertIn("完整 8 条召回", answer)
        self.assertIn("引文来源", answer)

    def test_kb_answer_uses_the_dedicated_kb_model(self) -> None:
        with mock.patch.dict(os.environ, {
                "DEEPSEEK_API_KEY": "sk-test",
                "DEEPSEEK_MODEL": "Qwen3.8-Flash-Next-bQzB",
                "KB_LLM_MODEL": "Qwen3.8-Flash-Next-bQzB",
        }), mock.patch.object(llm, "_chat", return_value="ok") as chat:
            llm.answer_from_context("去年营收?", "[1] 来源：甲.md\n营业收入 1 万元")

        self.assertEqual(chat.call_args.kwargs.get("model"), "Qwen3.8-Flash-Next-bQzB")

    def test_streaming_answer_emits_deltas_and_ignores_reasoning(self) -> None:
        class FakeStream:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def __iter__(self):
                events = [
                    {"choices": [{"delta": {"reasoning_content": "先想一想"}}]},
                    {"choices": [{"delta": {"content": "## 结论\n"}}]},
                    {"choices": [{"delta": {"content": "货币资金增加 [1]。"},
                                  "finish_reason": "stop"}]},
                ]
                lines = [f"data: {json.dumps(item, ensure_ascii=False)}\n\n"
                         for item in events]
                lines.append("data: [DONE]\n\n")
                return iter(line.encode("utf-8") for line in lines)

        meta: dict = {}
        with mock.patch.dict(os.environ, {
                "DEEPSEEK_API_KEY": "sk-test",
                "KB_LLM_MODEL": "Qwen3.8-Flash-Next-bQzB",
        }), mock.patch.object(llm.urllib.request, "urlopen",
                              return_value=FakeStream()) as call:
            chunks = list(llm.answer_from_context_stream(
                "如何变化", "[1] 来源：甲.md\n货币资金 1 万元", meta=meta))

        self.assertEqual(chunks, ["## 结论\n", "货币资金增加 [1]。"])
        self.assertEqual(meta["reasoning_chars"], len("先想一想"))
        self.assertEqual(meta["finish_reason"], "stop")
        payload = json.loads(call.call_args.args[0].data)
        self.assertTrue(payload["stream"])
        self.assertEqual(payload["model"], "Qwen3.8-Flash-Next-bQzB")

    def test_stream_with_only_reasoning_fails_loudly(self) -> None:
        class ReasoningOnlyStream:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def __iter__(self):
                event = {"choices": [{"delta": {"reasoning_content": "想了很多"},
                                      "finish_reason": "length"}]}
                return iter([f"data: {json.dumps(event, ensure_ascii=False)}\n\n".encode()])

        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "sk-test"}), \
             mock.patch.object(llm.urllib.request, "urlopen",
                               return_value=ReasoningOnlyStream()):
            with self.assertRaises(llm.ModelEmptyResponse) as ctx:
                list(llm.answer_from_context_stream("问题", "[1] 来源：甲.md\n资料"))
        self.assertIn("Qwen3.8-Flash-Next-bQzB", str(ctx.exception))

    def test_ask_stream_callbacks_feed_the_same_final_answer(self) -> None:
        chunks: list[str] = []
        stages: list[str] = []

        def fake_stream(_question, _context, **kwargs):
            kwargs["meta"].update({"finish_reason": "stop"})
            yield "## 结论\n"
            yield "应收账款下降 [1]。"

        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "sk-test"}), \
             mock.patch.object(llm, "answer_from_context_stream",
                               side_effect=fake_stream):
            out = kb_qa.ask(
                "应收账款", kb_dir=self.kb_dir, top_k=3, use_llm=True,
                on_delta=chunks.append,
                on_stage=lambda stage, _data: stages.append(stage),
            )

        self.assertEqual(out["answer"], "".join(chunks))
        self.assertEqual(out["answer_source"], "llm")
        self.assertIn("generating", stages)

    def test_prompt_wrapper_marks_call_as_internal(self) -> None:
        """真正发请求的那一层：带上【参考资料】标记，且 scope=internal。"""

        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "sk-test"}), \
             mock.patch.object(llm, "_chat", return_value="ok") as chat:
            out = llm.answer_from_context("去年营收?", "[1] 来源：甲.md\n营业收入 1 万元")
        self.assertEqual(out, "ok")
        messages, kwargs = chat.call_args[0][0], chat.call_args[1]
        self.assertIn("【参考资料】", messages[1]["content"])
        self.assertIn("【问题】", messages[1]["content"])
        self.assertEqual(kwargs.get("scope"), "internal")
        self.assertIn("完全依据", messages[0]["content"])
        self.assertIn("不得编造", messages[0]["content"])
        self.assertIn("## 结论", messages[0]["content"])
        self.assertIn("## 关注点", messages[0]["content"])

    def test_prompt_distinguishes_dash_zero_from_missing_values(self) -> None:
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "sk-test"}), \
             mock.patch.object(llm, "_chat", return_value="ok") as chat:
            llm.answer_from_context("应付股利是多少？", "[1] 来源：甲.md\n应付股利=-")

        system = chat.call_args[0][0][0]["content"]
        self.assertIn("缺失", system)
        self.assertIn("不是0", system)
        self.assertIn("横线", system)
        self.assertIn("按 0 处理", system)

    def test_prompt_marks_deterministic_comparison_as_calculated(self) -> None:
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "sk-test"}), \
             mock.patch.object(llm, "_chat", return_value="ok") as chat:
            llm.answer_from_context(
                "两期报表如何变化",
                "[1] 来源：甲.md\n货币资金 1 万元",
                calculated="| 指标 | 2024 | 2025 |\n| 货币资金 | 1 | 2 |",
            )
        user = chat.call_args[0][0][1]["content"]
        self.assertIn("【系统计算的对比数据】", user)
        self.assertIn("不要重新计算", chat.call_args[0][0][0]["content"])

    def test_citations_mark_which_ones_the_answer_used(self) -> None:
        """引用清单是召回结果；要标出哪几条真的被答案用到（用户最容易误解的地方）。"""

        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "sk-test"}), \
             mock.patch.object(llm, "answer_from_context",
                               return_value="资料只提到了一处口径 [1]。"):
            out = kb_qa.ask("应收账款周转天数", kb_dir=self.kb_dir, top_k=4, use_llm=True)
        self.assertEqual(out["answer_source"], "llm")
        self.assertTrue(out["citations"], "这个查询应当有命中")
        self.assertEqual(out["used_count"], 1)
        self.assertEqual([c["used"] for c in out["citations"]],
                         [c["index"] == 1 for c in out["citations"]])

    def test_excerpt_mode_counts_every_citation_as_used(self) -> None:
        out = kb_qa.ask("应收账款", kb_dir=self.kb_dir, top_k=3, use_llm=False)
        self.assertEqual(out["used_count"], len(out["citations"]))
        self.assertTrue(all(c["used"] for c in out["citations"]))

    def test_data_boundary_block_degrades_without_egress(self) -> None:
        """数据边界拦截时必须退回原文片段，且不能真的发出请求。"""

        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "sk-test",
                                          "DEEPSEEK_BASE_URL": "https://api.deepseek.com",
                                          "KB_LLM_ALLOW_INTERNAL": "0",
                                          "KB_BLOCK_INTERNAL_EGRESS": "1"}), \
             mock.patch.object(llm.urllib.request, "urlopen",
                               side_effect=AssertionError("不该发出网络请求")):
            out = kb_qa.ask("应收账款", kb_dir=self.kb_dir, top_k=3, use_llm=True)
        self.assertEqual(out["answer_source"], "excerpts")
        self.assertIn("数据边界", out["answer"])
        self.assertTrue(out["citations"])
        self.assertTrue(any("数据边界" in w for w in out["warnings"]))

    @needs_vector
    def test_retrieval_mode_is_reported(self) -> None:
        out = kb_qa.ask("客户回款情况恶化", kb_dir=self.kb_dir, top_k=3,
                        retrieval="hybrid", use_llm=False)
        self.assertEqual(out["retrieval"], "hybrid")
        self.assertTrue(out["vector"]["used"], "混合模式下向量应被真正用到")
        self.assertEqual(out["vector"]["coverage"], 1.0)


if __name__ == "__main__":  # pragma: no cover
    unittest.main(verbosity=2)
