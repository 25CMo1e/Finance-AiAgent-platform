"""Manual live smoke test for the MCP-backed financial research stack.

This consumes a small amount of MCP quota and is intentionally not part of
``unittest discover``.
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from comps_agent import mdrender
from comps_agent.agent_service import ReportService
from comps_agent.agent_session import AgentSessionStore
from comps_agent.mcp_client import MCPClient
from comps_agent.mcp_finance import MCPFinanceService


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--target", default="300033.SZ")
    parser.add_argument("--peer", action="append", default=[])
    parser.add_argument("--period", default="20260630")
    parser.add_argument("--trade-date", default="2026-10-21")
    args = parser.parse_args()

    client = MCPClient()
    tools = client.list_tools("stock")
    assert len(tools) == 10, f"expected 10 stock tools, got {len(tools)}"
    print("tools/list stock:", ",".join(item["name"] for item in tools))

    peers = args.peer or ["300059.SZ"]
    with tempfile.TemporaryDirectory(prefix="ifind-agent-live-") as tmp:
        session = AgentSessionStore(Path(tmp)).create(owner="live-smoke")
        service = ReportService(MCPFinanceService(client), session)
        result = service.generate(
            target=args.target,
            peers=peers,
            prompt="同花顺 MCP 冒烟测试",
            period=args.period,
            trade_date=args.trade_date,
        )
        report = Path(result["report_md"])
        assert report.is_file() and report.stat().st_size > 1000
        text = report.read_text(encoding="utf-8")
        assert "同花顺 MCP" in text
        assert "EV / LTM Revenue" in text
        assert "<table" in mdrender.render(result["report_markdown"])
        assert "## 行业价值链与商业模式" in result["report_markdown"]
        assert "valuation_table" in result["tables"]
        assert result["final_answer_mode"] == "report"
        charts = service.charts_for(result["dataset_id"])
        assert {item["kind"] for item in charts["charts"]} == {
            "valuation", "rule40", "bubble"
        }
        assert all(Path(item["path"]).read_text(encoding="utf-8").startswith("<svg")
                   for item in charts["charts"])
        print("report:", report)
        print("charts:", [item["path"] for item in charts["charts"]])
        print(
            "companies:",
            [(item["name"], item["ltm_revenue"], item["ev"]) for item in result["companies"]],
        )
        print("live smoke: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
