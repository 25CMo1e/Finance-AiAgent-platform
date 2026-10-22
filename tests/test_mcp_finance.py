import json
import unittest

from comps_agent.mcp_finance import MCPFinanceService, normalize_code


def mcp_answer(answer):
    inner = json.dumps(
        {"code": 1, "msg": "success", "data": {"answer": answer}},
        ensure_ascii=False,
    )
    return {
        "ok": True,
        "status_code": 200,
        "data": {"result": {"content": [{"type": "text", "text": inner}]}},
    }


class FakeMCP:
    def __init__(self):
        self.calls = []

    def call_tool(self, server_type, tool_name, params, timeout=60):
        self.calls.append((server_type, tool_name, params))
        query = params.get("query", "")
        if tool_name == "get_stock_financials":
            return mcp_answer(
                "|证券代码|证券简称|日期|营业收入（单位：元）|营业总收入（单位：元）|"
                "毛利（单位：元）|营业利润（单位：元）|归属于母公司所有者的净利润（单位：元）|"
                "资产总计（单位：元）|负债合计（单位：元）|货币资金（单位：元）|"
                "带息债务（单位：元）|净债务（单位：元）|\n"
                "|---|---|---|---|---|---|---|---|---|---|---|---|---|\n"
                "|300033.SZ|同花顺|20260630|26.4565亿|26.4565亿|23.5387亿|9.01亿|"
                "9.5231亿|143.0835亿|66.358亿|124.4882亿|0|-12448817873.68|"
            )
        if tool_name == "get_stock_shareholders":
            return mcp_answer(
                "|证券代码|证券简称|日期|总股本（单位：股）|\n"
                "|---|---|---|---|\n"
                "|300033.SZ|同花顺|20261021|7.5264亿|"
            )
        if tool_name == "get_stock_performance":
            return mcp_answer(
                "|证券代码|证券简称|收盘价|\n"
                "|---|---|---|\n"
                "|300033.SZ|同花顺|195.85|"
            )
        if tool_name == "get_stock_info":
            return mcp_answer(
                "|证券代码|证券简称|所属同花顺行业|主营业务|\n"
                "|---|---|---|---|\n"
                "|300033.SZ|同花顺|计算机-软件开发|金融信息服务|"
            )
        if tool_name == "get_edb_data":
            return mcp_answer(
                "|日期|美元兑人民币中间价|\n"
                "|---|---|\n"
                "|20261021|7.1|"
            )
        raise AssertionError((server_type, tool_name, query))


class MissingOnceMCP(FakeMCP):
    def __init__(self):
        super().__init__()
        self.calls = []

    def call_tool(self, server_type, tool_name, params, timeout=60):
        query = params.get("query", "")
        self.calls.append((server_type, tool_name, params))
        if tool_name == "get_stock_financials" and query.endswith(
            "毛利、营业利润、归属于母公司所有者的净利润"
        ):
            return mcp_answer(
                "|证券代码|证券简称|毛利（单位：元）|营业利润（单位：元）|"
                "归属于母公司所有者的净利润（单位：元）|\n"
                "|---|---|---|---|---|\n"
                "|300033.SZ|同花顺|23.5387亿|9.01亿|9.5231亿|"
            )
        if tool_name == "get_stock_financials":
            return mcp_answer(
                "|证券代码|证券简称|营业收入（单位：元）|营业总收入（单位：元）|"
                "资产总计（单位：元）|负债合计（单位：元）|"
                "货币资金（单位：元）|带息债务（单位：元）|净债务（单位：元）|\n"
                "|---|---|---|---|---|---|---|---|\n"
                "|300033.SZ|同花顺|26.4565亿|26.4565亿|143.0835亿|"
                "66.358亿|124.4882亿|0|-12448817873.68|"
            )
        return super().call_tool(server_type, tool_name, params, timeout)


class McpFinanceTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeMCP()
        self.service = MCPFinanceService(self.fake)

    def test_normalize_code_accepts_common_formats(self):
        self.assertEqual(normalize_code("300033"), "300033.SZ")
        self.assertEqual(normalize_code("sz300033"), "300033.SZ")
        self.assertEqual(normalize_code("600030.sh"), "600030.SH")
        self.assertEqual(normalize_code("00700.HK"), "00700.HK")

    def test_extracts_financial_fields_by_header(self):
        response = self.fake.call_tool(
            "stock", "get_stock_financials", {"query": "x"}
        )
        row = self.service.extract_row_for_code(response, "300033.SZ")
        self.assertEqual(row["证券简称"], "同花顺")
        self.assertAlmostEqual(row["营业收入（单位：元）"], 2_645_650_000.0)

    def test_fetch_period_normalizes_canonical_fields(self):
        result = self.service.fetch_period("300033.SZ", "20260630")
        self.assertEqual(result["name"], "同花顺")
        self.assertAlmostEqual(result["fields"]["revenue"], 2_645_650_000.0)
        self.assertAlmostEqual(result["fields"]["gross_profit"], 2_353_870_000.0)
        self.assertAlmostEqual(result["fields"]["op_profit"], 901_000_000.0)
        self.assertAlmostEqual(result["fields"]["net_profit"], 952_310_000.0)
        self.assertAlmostEqual(
            result["fields"]["net_debt"], -12_448_817_873.68
        )

    def test_fetch_snapshot_combines_period_market_and_industry(self):
        result = self.service.fetch_snapshot(
            "300033.SZ", "20260630", "2026-10-21"
        )
        self.assertAlmostEqual(
            result["flow"]["revenue"], 2_645_650_000.0
        )
        self.assertAlmostEqual(
            result["balance"]["cash"], 12_448_820_000.0
        )
        self.assertAlmostEqual(result["market"]["close"], 195.85)
        self.assertAlmostEqual(result["market"]["shares"], 752_640_000.0)
        self.assertIn("计算机", result["industry"])
        self.assertEqual(result["currency"], "CNY")

    def test_fetch_fx_uses_mcp_edb(self):
        result = self.service.fetch_fx("CNY", "2026-10-21")
        self.assertAlmostEqual(result["rate"], 7.1)
        self.assertEqual(result["date"], "20261021")

    def test_missing_financial_metric_is_none(self):
        fake = FakeMCP()
        service = MCPFinanceService(fake)
        result = service.financial_values(
            {"证券代码": "300033.SZ", "营业收入（单位：元）": "--"}
        )
        self.assertIsNone(result["revenue"])

    def test_missing_metrics_are_retried_in_one_smaller_query(self):
        fake = MissingOnceMCP()
        service = MCPFinanceService(fake)
        result = service.fetch_period("300033.SZ", "20260630")
        self.assertAlmostEqual(result["fields"]["gross_profit"], 2_353_870_000.0)
        self.assertAlmostEqual(result["fields"]["op_profit"], 901_000_000.0)
        self.assertEqual(
            len([call for call in fake.calls if call[1] == "get_stock_financials"]),
            2,
        )
