import tempfile
import unittest
from pathlib import Path

from comps_agent import tools
from comps_agent.agent_service import (
    ReportService,
    register_report_tools,
    set_report_service,
)
from comps_agent.agent_session import AgentSessionStore


class FakeFinance:
    def resolve_company(self, value):
        return {"code": value, "name": value, "market": "CN", "source": "test"}

    def fetch_period(self, code, period):
        scale = 1.0 if code == "300033.SZ" else 0.5
        year = int(period[:4])
        if period.endswith("0630"):
            current = 110e9 * scale
            gross = 66e9 * scale
            operating = 22e9 * scale
            net = 11e9 * scale
        elif period.endswith("0331"):
            current = 50e9 * scale
            gross = 30e9 * scale
            operating = 10e9 * scale
            net = 5e9 * scale
        elif period.endswith("1231"):
            current = 200e9 * scale
            gross = 120e9 * scale
            operating = 40e9 * scale
            net = 20e9 * scale
        else:
            current = 100e9 * scale if year % 2 == 0 else 45e9 * scale
            gross = current * 0.55
            operating = current * 0.2
            net = current * 0.1
        return {
            "code": code,
            "name": "同花顺" if code == "300033.SZ" else "东方财富",
            "currency": "CNY",
            "period": period,
            "fields": {
                "revenue": current,
                "total_revenue": current,
                "gross_profit": gross,
                "op_profit": operating,
                "net_profit": net,
            },
            "sources": ["MCP:test"],
        }

    def fetch_snapshot(self, code, period, trade_date):
        scale = 1.0 if code == "300033.SZ" else 0.5
        return {
            "code": code,
            "name": "同花顺" if code == "300033.SZ" else "东方财富",
            "currency": "CNY",
            "period": period,
            "trade_date": trade_date,
            "flow": {},
            "balance": {
                "total_assets": 300e9 * scale,
                "total_liabilities": 100e9 * scale,
                "cash": 30e9 * scale,
                "interest_bearing_debt": 50e9 * scale,
                "net_debt": 20e9 * scale,
            },
            "market": {"close": 10.0, "shares": 20e9 * scale},
            "industry": "计算机",
            "business": "金融信息服务",
            "sources": ["MCP:test"],
        }

    def fetch_fx(self, currency, date):
        return {"currency": currency, "rate": 1.0, "date": date, "source": "test"}


class AgentServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = AgentSessionStore(Path(self.tmp.name))
        self.session = self.store.create()
        self.service = ReportService(FakeFinance(), self.session)
        register_report_tools()
        set_report_service(self.service)

    def tearDown(self):
        set_report_service(None)
        self.tmp.cleanup()

    def test_report_uses_calculation_artifact_and_explicit_export(self):
        result = self.service.generate(
            target="300033.SZ",
            peers=["300059.SZ"],
            prompt="测试同行比较",
            period="20260630",
            trade_date="2026-10-21",
        )

        self.assertTrue(Path(result["report_md"]).is_file())
        self.assertTrue(Path(result["dataset"]).is_file())
        self.assertTrue(Path(result["calculated"]).is_file())
        self.assertNotIn("report_docx", result)

        exported = self.service.export(result["report_md"], formats=("docx",))
        self.assertTrue(Path(exported["docx"]).is_file())

    def test_report_contains_deterministic_multiples(self):
        result = self.service.generate(
            target="300033.SZ",
            peers=["300059.SZ"],
            prompt="测试同行比较",
            period="20260630",
            trade_date="2026-10-21",
        )
        text = Path(result["report_md"]).read_text(encoding="utf-8")
        self.assertIn("EV / LTM Revenue", text)
        self.assertIn("同花顺", text)
        self.assertIn("东方财富", text)

    def test_report_result_contains_markdown_tables_and_structure(self):
        result = self.service.generate(
            target="300033.SZ",
            peers=["300059.SZ"],
            period="20260630",
            trade_date="2026-10-21",
        )
        self.assertIn("EV / LTM Revenue", result["report_markdown"])
        self.assertIn("valuation_table", result["tables"])
        self.assertEqual(result["final_answer_mode"], "report")
        self.assertIn("## 行业价值链与商业模式", result["structure"]["markdown"])
        self.assertTrue(Path(result["tables_path"]).is_file())
        self.assertTrue(Path(result["structure_path"]).is_file())
        paths = {item["path"] for item in result["artifacts"]}
        self.assertIn("reports/report.md", paths)
        self.assertTrue(any(path.endswith("valuation.svg") for path in paths))

    def test_report_tool_is_registered_and_query_reads_calculated_data(self):
        outcome = tools.call(
            "generate_comps_report",
            target="300033.SZ",
            peers=["300059.SZ"],
            prompt="工具测试",
            period="20260630",
            trade_date="2026-10-21",
        )
        self.assertTrue(outcome["ok"], outcome)
        result = outcome["result"]
        dataset_id = Path(result["dataset"]).stem
        query = tools.call("query_comps_result", dataset_id=dataset_id)
        self.assertTrue(query["ok"], query)
        self.assertIn("metrics", query["result"])
