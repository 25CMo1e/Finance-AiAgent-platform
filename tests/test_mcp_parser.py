import json
import unittest

from comps_agent.mcp_parser import (
    parse_markdown_tables,
    parse_percent,
    parse_quantity,
    unwrap_mcp_result,
)


class McpParserTests(unittest.TestCase):
    def test_unwraps_nested_content_json(self):
        raw = {
            "ok": True,
            "data": {
                "result": {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(
                                {"code": 1, "data": {"answer": "ok"}},
                                ensure_ascii=False,
                            ),
                        }
                    ]
                }
            },
        }
        self.assertEqual(unwrap_mcp_result(raw)["data"]["answer"], "ok")

    def test_malformed_content_is_returned_as_text(self):
        raw = {"data": {"result": {"content": [{"type": "text", "text": "plain"}]}}}
        self.assertEqual(unwrap_mcp_result(raw)["text"], "plain")

    def test_parses_multiple_markdown_tables_without_fixed_column_order(self):
        text = (
            "|证券简称|营业收入（单位：元）|\n"
            "|---|---|\n"
            "|同花顺|26.4565亿|\n\n"
            "|证券简称|毛利率（单位：%）|\n"
            "|---|---:|\n"
            "|同花顺|89.7555|"
        )
        tables = parse_markdown_tables(text)
        self.assertEqual(len(tables), 2)
        self.assertEqual(tables[0][0]["证券简称"], "同花顺")
        self.assertEqual(
            parse_quantity(tables[0][0]["营业收入（单位：元）"]),
            2_645_650_000.0,
        )
        self.assertAlmostEqual(
            parse_percent(tables[1][0]["毛利率（单位：%）"]),
            0.897555,
        )

    def test_parses_chinese_units_longest_first(self):
        self.assertAlmostEqual(
            parse_quantity("2.1129万亿"), 2_112_900_000_000.0, delta=0.01
        )
        self.assertAlmostEqual(
            parse_quantity("5057.414亿"), 505_741_400_000.0, delta=0.01
        )
        self.assertEqual(parse_quantity("12.5万"), 125_000.0)

    def test_parses_numeric_and_empty_quantity(self):
        self.assertEqual(parse_quantity(-12448817873.68), -12448817873.68)
        self.assertEqual(parse_quantity("1,234.5"), 1234.5)
        self.assertIsNone(parse_quantity(""))
        self.assertIsNone(parse_quantity("\t"))

    def test_parses_presuffixed_percentages(self):
        self.assertAlmostEqual(parse_percent("48.6819%"), 0.486819)
        self.assertAlmostEqual(parse_percent("48.6819"), 0.486819)
        self.assertIsNone(parse_percent("-"))

    def test_ignores_non_table_lines(self):
        text = "说明文字\n|A|B|\n|---|---|\n|1|2|\n说明文字"
        self.assertEqual(parse_markdown_tables(text), [[{"A": "1", "B": "2"}]])
