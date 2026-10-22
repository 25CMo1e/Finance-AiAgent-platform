"""Command-line entry point for the MCP-backed financial research system."""

from __future__ import annotations

import argparse
import shutil
import sys
import time
from pathlib import Path
from typing import Callable, Optional

from comps_agent import documents
from comps_agent.agent_service import ReportService
from comps_agent.agent_session import AgentSessionStore
from comps_agent.finance_math import latest_report_period
from comps_agent.llm import available, generate_report
from comps_agent.mcp_client import MCPClient
from comps_agent.mcp_finance import MCPFinanceService
from comps_agent.plan import apply_document_insight, parse as parse_plan


DEFAULT_PROMPT = (
    "帮我做一份可比公司分析：先确定目标公司与可比组，再给出 EV/Revenue、"
    "EV/Gross Profit、增长率、利润率等关键指标。"
)


def run(
    prompt: str,
    out_dir: Path,
    use_llm: bool = False,
    log: Optional[Callable[[str], None]] = None,
    meta: Optional[dict] = None,
    files: Optional[list] = None,
) -> Path:
    emit = log if log is not None else print
    files = [item for item in (files or []) if item]
    if not (prompt or "").strip() and files:
        prompt = "根据目标公司提供的材料，完成一份可比公司分析。"

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    emit("[1/4] 读取目标公司材料并解析研究计划…")
    doc_insight = None
    if files:
        doc_insight = documents.load(files, target_hint=prompt, log=emit)

    plan = parse_plan(prompt, use_llm=available())
    if doc_insight is not None and not doc_insight.empty:
        plan = apply_document_insight(plan, doc_insight)
    target = plan.target.ticker or plan.target.name
    peers = [item.ticker or item.name for item in plan.peers]
    if not target:
        raise ValueError("未能从需求中识别目标公司，请写明公司名称或代码。")
    if not peers:
        raise ValueError(
            "未识别到可比公司。请使用“金融研究 Agent”页进行开放式选股，"
            "或在需求中明确列出可比公司。"
        )
    emit(f"        目标：{target}；可比组：{'、'.join(peers)}")
    if meta is not None:
        meta["plan"] = {
            "target": target,
            "sector": plan.sector,
            "peers": peers,
            "source": plan.source,
            "warnings": list(plan.warnings),
        }

    emit("[2/4] 通过同花顺 MCP 获取财务、行情和行业数据…")
    session = AgentSessionStore(out_dir / "agent_sessions").create()
    service = ReportService(MCPFinanceService(MCPClient()), session)
    result = service.generate(
        target=target,
        peers=peers,
        prompt=prompt,
        period=latest_report_period(),
        trade_date=time.strftime("%Y-%m-%d"),
    )
    emit(f"        已生成数据集：{result['dataset']}")

    report_md = Path(result["report_md"])
    text = report_md.read_text(encoding="utf-8")
    if use_llm and available():
        emit("[3/4] 调用模型重写分析叙述（数字保持不变）…")
        try:
            text = generate_report(text, prompt)
        except Exception as exc:  # noqa: BLE001
            emit(f"        叙述层失败，保留确定性底稿：{exc}")

    output_report = out_dir / "report.md"
    output_report.write_text(text, encoding="utf-8")
    charts_src = report_md.parent / "charts"
    if charts_src.is_dir():
        shutil.copytree(charts_src, out_dir / "charts", dirs_exist_ok=True)

    emit("[4/4] 导出 Word / PDF…")
    exported = service.export(str(output_report), formats=("docx", "pdf"))
    for fmt, path in exported.items():
        emit(f"        已导出 {fmt}: {path}")
    emit(f"完成：{output_report}")
    return output_report


def main() -> None:
    if "--gui" in sys.argv[1:]:
        from comps_agent.gui import main as gui_main

        gui_main([item for item in sys.argv[1:] if item != "--gui"])
        return

    parser = argparse.ArgumentParser(description="MCP financial research agent")
    parser.add_argument("prompt", nargs="?", default=DEFAULT_PROMPT)
    parser.add_argument("--out", default="output")
    parser.add_argument("--llm", action="store_true")
    parser.add_argument("--gui", action="store_true")
    parser.add_argument("--files", nargs="*", default=[])
    args = parser.parse_args()
    report = run(
        args.prompt,
        Path(args.out),
        use_llm=args.llm,
        files=[Path(item) for item in args.files],
    )
    print(f"Report written to {report.resolve()}")


if __name__ == "__main__":
    main()
