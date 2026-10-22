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
from comps_agent.peer_analysis import PeerAnalysisSkills, register_peer_analysis_tools
from tests.test_agent_service import FakeFinance


class PeerSkillTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        session = AgentSessionStore(Path(self.tmp.name)).create()
        self.service = ReportService(FakeFinance(), session)
        self.skills = PeerAnalysisSkills(self.service)
        register_report_tools()
        register_peer_analysis_tools()
        set_report_service(self.service)

    def tearDown(self):
        set_report_service(None)
        self.tmp.cleanup()

    def test_resolve_peer_set_keeps_explicit_candidates(self):
        out = self.skills.resolve_peer_set(
            "300033.SZ",
            candidate_peers=["300059.SZ", "600030.SH"],
        )
        self.assertEqual(out["target"]["code"], "300033.SZ")
        self.assertEqual(len(out["peers"]), 2)

    def test_run_returns_terminal_report(self):
        out = self.skills.run_peer_analysis(
            target="300033.SZ",
            peers=["300059.SZ"],
            prompt="同行分析",
            period="20260630",
            trade_date="2026-10-21",
        )
        self.assertEqual(out["final_answer_mode"], "report")
        self.assertIn("同行比较明细表", out["report_markdown"])
        self.assertIn("valuation_table", out["tables"])

    def test_table_and_structure_skills_read_saved_dataset(self):
        result = self.skills.run_peer_analysis(
            target="300033.SZ",
            peers=["300059.SZ"],
            period="20260630",
            trade_date="2026-10-21",
        )
        tables = self.skills.build_peer_tables(result["dataset_id"])
        structure = self.skills.analyze_peer_structure(result["dataset_id"])
        self.assertIn("valuation_table", tables)
        self.assertIn("## 综合定位", structure["markdown"])

    def test_registered_run_tool_returns_report(self):
        out = tools.call(
            "run_peer_analysis",
            target="300033.SZ",
            peers=["300059.SZ"],
            prompt="工具测试",
            period="20260630",
            trade_date="2026-10-21",
        )
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["result"]["final_answer_mode"], "report")

    def test_build_peer_charts_returns_three_svg_artifacts(self):
        result = self.skills.run_peer_analysis(
            target="300033.SZ",
            peers=["300059.SZ"],
            period="20260630",
            trade_date="2026-10-21",
        )
        charts = self.skills.build_peer_charts(result["dataset_id"])
        self.assertEqual(
            {item["kind"] for item in charts["charts"]},
            {"valuation", "rule40", "bubble"},
        )
        for item in charts["charts"]:
            self.assertTrue(Path(item["path"]).is_file())
            self.assertIn("<svg", Path(item["path"]).read_text(encoding="utf-8"))
            self.assertIn("![", item["markdown"])

    def test_registered_chart_tool_returns_svg(self):
        result = self.skills.run_peer_analysis(
            target="300033.SZ",
            peers=["300059.SZ"],
            period="20260630",
            trade_date="2026-10-21",
        )
        out = tools.call(
            "build_peer_charts",
            dataset_id=result["dataset_id"],
            chart_types=["valuation"],
        )
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["result"]["charts"][0]["kind"], "valuation")
