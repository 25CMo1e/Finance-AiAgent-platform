"""数据治理原型：文件台账、跨文件差异与人工确认。"""

from __future__ import annotations

import base64
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from comps_agent import gov, gui
from tests.test_table_index import _docx_shareholder_fixture, _pptx_table_fixture


CSV_5000 = (
    "指标,2025年,2024年,单位\n"
    "营业收入,5000,4000,万元\n"
    "净利润,500,400,万元\n"
).encode("utf-8")


class TestGovernanceScan(unittest.TestCase):
    def test_cross_file_conflict_normalises_units(self) -> None:
        result = gov.scan([
            ("2025年经营数据.csv", CSV_5000),
            ("2025年尽调纪要.txt",
             "2025年营业收入为4,800万元，净利润为500万元。".encode("utf-8")),
        ])

        self.assertEqual(result["summary"]["files"], 2)
        self.assertEqual(result["summary"]["parsed"], 2)
        self.assertEqual(len(result["conflicts"]), 1)
        conflict = result["conflicts"][0]
        self.assertEqual(conflict["metric"], "营业收入")
        self.assertEqual(conflict["period"], "2025")
        self.assertAlmostEqual(
            next(fact for fact in result["facts"]
                 if fact["file"].endswith(".csv")
                 and fact["metric"] == "营业收入"
                 and fact["period"] == "2025")["value_base"],
            50_000_000.0,
        )
        self.assertIn("200.00万元", conflict["difference"])
        self.assertEqual(conflict["review_status"], "待确认")

    def test_version_signal_changes_conflict_type(self) -> None:
        draft = "指标,2025年,单位\n营业收入,5000,万元\n".encode("utf-8")
        final = "指标,2025年,单位\n营业收入,4800,万元\n".encode("utf-8")
        result = gov.scan([
            ("2025年经营数据-草稿.csv", draft),
            ("2025年经营数据-终稿.csv", final),
        ])

        self.assertEqual(len(result["conflicts"]), 1)
        conflict = result["conflicts"][0]
        self.assertEqual(conflict["type"], "version_conflict")
        self.assertEqual(conflict["a"]["file"], "2025年经营数据-终稿.csv")
        self.assertEqual(conflict["a"]["status"], "final")
        self.assertIn("终稿", conflict["suggestion"])

    def test_bad_file_does_not_stop_scan_and_duplicates_are_flagged(self) -> None:
        result = gov.scan([
            ("2025年经营数据.csv", CSV_5000),
            ("副本-2025年经营数据.csv", CSV_5000),
            ("坏文件.xyz", b"\x00\x01\x02"),
        ])

        self.assertEqual(result["summary"]["files"], 3)
        self.assertEqual(result["summary"]["parse_failed"], 1)
        self.assertEqual(result["summary"]["duplicates"], 1)
        bad = next(item for item in result["ledger"] if item["name"] == "坏文件.xyz")
        self.assertFalse(bad["parse_ok"])
        self.assertTrue(bad["parse_note"])

    def test_scan_does_not_modify_source_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "2025年经营数据.csv"
            path.write_bytes(CSV_5000)
            before = path.read_bytes()
            gov.scan([path])
            self.assertEqual(path.read_bytes(), before)

    def test_review_is_persisted_and_merged_on_rescan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            review_file = Path(tmp) / "reviews.json"
            files = [
                ("2025年经营数据.csv", CSV_5000),
                ("2025年尽调纪要.txt",
                 "2025年营业收入为4,800万元。".encode("utf-8")),
            ]
            with mock.patch.dict(os.environ, {"COMPS_GOV_REVIEWS": str(review_file)}):
                first = gov.scan(files)
                conflict_id = first["conflicts"][0]["id"]
                saved = gov.save_review(conflict_id, "confirmed", chosen="a",
                                        note="采用报表数")
                self.assertTrue(saved["ok"])
                second = gov.scan(files)

        conflict = second["conflicts"][0]
        self.assertEqual(conflict["review_status"], "已确认")
        self.assertEqual(conflict["review_chosen"], "a")
        self.assertEqual(conflict["review_note"], "采用报表数")
        self.assertEqual(second["summary"]["pending"], 0)

    def test_entity_suffixes_are_merged_for_comparison(self) -> None:
        left = "指标,2025年,单位\n其中：营业收入,5000,万元\n".encode("utf-8")
        right = "2025年营业收入为4,800万元。".encode("utf-8")
        result = gov.scan([
            ("XX集团有限公司2025年报表.csv", left),
            ("XX有限公司2025年尽调.txt", right),
        ])

        self.assertEqual(result["ledger"][0]["entity_key"], "XX")
        self.assertEqual(result["ledger"][1]["entity_key"], "XX")
        self.assertEqual(len(result["conflicts"]), 1)
        self.assertEqual(result["conflicts"][0]["metric"], "营业收入")

    def test_half_year_period_and_unit_from_document_text(self) -> None:
        result = gov.scan([
            ("2025年1-6月经营数据.csv",
             "指标,2025年1-6月,单位\n营业收入,5000,万元\n".encode("utf-8")),
            ("2025年1-6月说明.txt",
             "单位：万元\n营业收入 4800\n".encode("utf-8")),
        ])

        self.assertEqual({fact["period"] for fact in result["facts"]}, {"2025H1"})
        first = next(fact for fact in result["facts"] if fact["file"].endswith(".csv"))
        self.assertAlmostEqual(first["value_base"], 50_000_000.0)
        self.assertEqual(len(result["conflicts"]), 1)

    def test_turnover_rates_are_not_extracted_as_stock_metrics(self) -> None:
        result = gov.scan([(
            "2025年中报财务摘要.txt",
            (
                "单位：万元\n"
                "应收账款 7,774.61 7,145.36\n"
                "存货 1,235.68 1,321.84\n"
                "应收账款周转率 1.16 1.55\n"
                "存货周转率 4.76 5.39\n"
            ).encode("utf-8"),
        )])

        stock_values = {
            fact["value"]
            for fact in result["facts"]
            if fact["metric"] in {"应收账款", "存货"}
        }
        self.assertNotIn(1.16, stock_values)
        self.assertNotIn(1.55, stock_values)

    def test_pptx_table_uses_column_periods_without_false_conflicts(self) -> None:
        result = gov.scan([("谱析光晶财务摘要.pptx", _pptx_table_fixture())])

        stock_facts = [
            fact for fact in result["facts"]
            if fact["metric"] in {"应收账款", "存货"}
        ]
        self.assertIn(("2025H1", 1_235.68), {
            (fact["period"], fact["value"]) for fact in stock_facts
            if fact["metric"] == "存货"
        })
        self.assertIn(("2024", 1_321.84), {
            (fact["period"], fact["value"]) for fact in stock_facts
            if fact["metric"] == "存货"
        })
        self.assertNotIn(1.16, {fact["value"] for fact in stock_facts})
        self.assertNotIn(1.55, {fact["value"] for fact in stock_facts})
        self.assertEqual(result["conflicts"], [])

    def test_shareholder_register_uses_each_row_as_a_distinct_entity(self) -> None:
        result = gov.scan([(
            "半导体装备基金_成都创投_德贵资本_山东源禾.docx",
            _docx_shareholder_fixture(),
        )])

        contribution_facts = [
            fact for fact in result["facts"]
            if fact["metric"] == "股东出资额"
        ]
        self.assertEqual(
            {fact["entity_key"] for fact in contribution_facts},
            {"行稳二号", "爱杭煜达", "半导体装备基金"},
        )
        self.assertEqual(
            {fact["value"] for fact in contribution_facts},
            {17.3997, 20.9582, 30.9932},
        )
        self.assertEqual(result["conflicts"], [])

    def test_equity_transfer_capital_is_a_distinct_transaction_fact(self) -> None:
        contract = (
            "1. 泽涵同意以人民币3,000万元的价格将其持有的公司注册资本人民币30.9932万元"
            "对应的股权转让给丽水基金（“本次股权转让”）。\n"
            "2. 成都创投、成创智联和智汇润鑫于2026年12月22日签署股权转让协议。"
            "智汇润鑫同意以人民币1,896万元的价格将其持有的公司注册资本人民币19.5877万元"
            "对应的股权转让给成都创投，智汇润鑫同意以人民币104万元的价格将其持有的公司"
            "注册资本人民币1.0744万元对应的股权转让给成创智联。\n"
            "3. 安芯众义同意以人民币159万元的价格将其持有的公司注册资本人民币1.6426万元"
            "对应的股权转让给源禾致诚。\n"
            "4. 芯创同意以人民币1000万元的价格将其持有的公司注册资本人民币10.3311万元"
            "对应的股权转让给新芯智能。"
        ).encode("utf-8")

        result = gov.scan([("股权转让协议.txt", contract)])
        transfers = [
            fact for fact in result["facts"]
            if fact["metric"] == "股权转让对应注册资本"
        ]

        self.assertEqual(len(transfers), 5)
        self.assertEqual(
            {fact["entity"] for fact in transfers},
            {
                "泽涵 → 丽水基金",
                "智汇润鑫 → 成都创投",
                "智汇润鑫 → 成创智联",
                "安芯众义 → 源禾致诚",
                "芯创 → 新芯智能",
            },
        )
        self.assertEqual(
            {fact["value"] for fact in transfers},
            {30.9932, 19.5877, 1.0744, 1.6426, 10.3311},
        )
        self.assertEqual(result["conflicts"], [])

    def test_cross_file_conflicts_ignore_repeated_values_in_one_pdf(self) -> None:
        report = (
            "营业收入 23,837 11,106\n"
            "净利润 4,132 1,667\n"
            "盈利预测净利润（万元） 3,040 万 "
            "盈利预测净利润（万元） 4,153 万\n"
            "实际净利润（万元） 1,819.18 万 "
            "实际净利润（万元） 4,132 万\n"
        ).encode("utf-8")

        result = gov.scan([("投后管理报告-2026-10-20.txt", report)])

        self.assertGreater(result["summary"]["facts"], 0)
        self.assertEqual(result["conflicts"], [])

    def test_gui_scan_accepts_base64_upload_payload(self) -> None:
        payload = {"files": [{
            "name": "2025年经营数据.csv",
            "data": base64.b64encode(CSV_5000).decode("ascii"),
        }]}
        result = gui._gov_scan(payload)  # noqa: SLF001 - 页面请求体的入口

        self.assertTrue(result["ok"])
        self.assertEqual(result["summary"]["files"], 1)
        self.assertEqual(result["summary"]["facts"], 4)


if __name__ == "__main__":
    unittest.main()
