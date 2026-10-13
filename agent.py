"""CLI entry point for the comps agent.

Usage:
    python agent.py "帮我做 XX 公司的同行分析" [--out DIR] [--llm]
    python agent.py --demo [--out output]      # 内置演示报告（与输入无关）
    python agent.py --gui

The agent:
    1. parses the request into a plan (target company + comparable set),
    2. loads data for exactly that target through a pluggable DataSource,
    3. computes valuation metrics and benchmarks,
    4. renders SVG charts,
    5. writes a Markdown report (with an optional LLM polish pass).
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Callable, Optional

from comps_agent.charts import growth_valuation_bubble, rule_of_40_bars, valuation_bars
from comps_agent.data import SampleDataSource
from comps_agent import documents, tools
from comps_agent.live_data import PlannedDataSource
from comps_agent.llm import available, generate_report
from comps_agent.metrics import compute_metrics, scenario_implied_values
from comps_agent.plan import apply_document_insight, parse as parse_plan
from comps_agent.report import build_generic_report, build_report


DEFAULT_PROMPT = (
    "帮我做一份可比公司分析：先确定目标公司与可比组，再给出 EV/Revenue、"
    "EV/Gross Profit、增长率、利润率等关键指标。"
)


def run(
    prompt: str,
    out_dir: Path,
    use_llm: bool = False,
    log: Optional[Callable[[str], None]] = None,
    demo: bool = False,
    meta: Optional[dict] = None,
    files: Optional[list] = None,
) -> Path:
    """Analyse *prompt*. ``demo=True`` runs the canned offline sample instead."""

    emit = log if log is not None else print
    files = [f for f in (files or []) if f]
    if not (prompt or "").strip() and files:
        prompt = "根据目标公司提供的材料，完成一份可比公司分析。"

    out_dir.mkdir(parents=True, exist_ok=True)
    charts_dir = out_dir / "charts"
    charts_dir.mkdir(parents=True, exist_ok=True)

    total = 4 if demo else (6 if files else 5)
    step = 0

    def stamp(text: str) -> None:
        nonlocal step
        step += 1
        emit(f"[{step}/{total}] {text}")

    plan_summary = ""
    if demo:
        # Explicit demo mode: a canned reference report, unrelated to `prompt`.
        stamp("演示模式：载入内置样例数据（与你的输入无关）")
        if files:
            emit("        注意：演示模式会忽略你上传的材料。")
        inp = SampleDataSource().load()
    else:
        # 1. Read whatever the target provided, *before* fixing the plan, so the
        #    material can name the target and contribute same-industry peers.
        doc_insight = None
        if files:
            stamp("收集并解读目标公司提供的材料…")
            emit(f"        共 {len(files)} 个文件")
            doc_insight = documents.load(
                files, target_hint=prompt, log=lambda m: emit(m)
            )
            readable = sum(1 for f in (doc_insight.files or []) if f.get("ok"))
            emit(f"        可读文件：{readable}/{len(doc_insight.files or [])}")
            if doc_insight.target.get("name"):
                emit(f"        材料中的目标公司：{doc_insight.target.get('name')}")
            if doc_insight.companies:
                emit(f"        材料提到的同行业公司：{len(doc_insight.companies)} 家")
            for warning in doc_insight.warnings:
                emit(f"        注意：{warning}")
            if meta is not None:
                meta["documents"] = {
                    "files": doc_insight.files,
                    "target": doc_insight.target,
                    "companies": [c.get("name") for c in doc_insight.companies],
                }

        # 2. Turn the request into an explicit plan, then fetch data for *it*.
        stamp("解析需求（目标公司 / 可比组）…")
        plan = parse_plan(prompt, use_llm=available())
        if doc_insight is not None and not doc_insight.empty:
            plan = apply_document_insight(plan, doc_insight)
        plan_summary = plan.summary()
        emit(f"        {plan_summary}")
        for warning in plan.warnings:
            emit(f"        注意：{warning}")
        if meta is not None:
            meta["plan"] = {
                "target": plan.target.label,
                "target_name": plan.target.name,
                "target_ticker": plan.target.ticker or "",
                "sector": plan.sector,
                "peers": [p.label for p in plan.peers],
                "source": plan.source,
                "warnings": list(plan.warnings),
            }

        # 3. Data acquisition for that target only.
        stamp("采集数据…（美股 SEC + 行情｜A股 同花顺 iFinD；其余用搜索 + 模型抽取）")
        inp = PlannedDataSource(plan, log=lambda m: emit(m)).load()
        # Keep the material reading on the analysis input even if a custom data
        # source did not carry it through (the report renders it separately).
        if doc_insight is not None and not doc_insight.empty and not inp.documents:
            inp.documents = doc_insight.to_dict()
        sources = sorted({c.data_quality for c in inp.companies if c.data_quality})
        emit(f"        目标：{inp.target_name or inp.target_ticker}｜可比对象 {len(inp.companies) - 1} 家")
        for s in sources:
            emit(f"        数据来源：{s}")
        # 「没取到 SEC」不等于「全是二手」：A 股走同花顺/腾讯自选股同样是一手源，
        # 所以判据是"有没有任何非搜索来源"，而不是"有没有 SEC"。
        authoritative = [c for c in inp.companies
                         if c.data_quality and "搜索" not in c.data_quality]
        if inp.companies and not authoritative:
            emit("        注意：本次没有取到权威数据源（SEC / 同花顺 iFinD / 腾讯自选股），"
                 "全部为搜索 + 模型二手口径。")

    # 4. Valuation math.
    stamp("计算估值倍数（EV/Revenue、EV/Gross Profit、Rule of 40、增长调整倍数）…")
    metrics = compute_metrics(inp)
    scenarios = scenario_implied_values(inp)

    # 5. Charts.
    stamp("渲染 SVG 图表…")
    chart_files = {
        "valuation": valuation_bars(metrics["rows"], charts_dir / "valuation.svg"),
        "rule40": rule_of_40_bars(metrics["rows"], charts_dir / "rule_of_40.svg"),
        "bubble": growth_valuation_bubble(metrics["rows"], charts_dir / "growth_valuation.svg"),
    }
    chart_rel = {k: f"charts/{v.name}" for k, v in chart_files.items()}
    for p in chart_files.values():
        emit(f"        {p.relative_to(out_dir)}")

    # 6. Deterministic base report (numbers and tables are authoritative here).
    stamp("生成报告底稿（数字与表格由确定性引擎计算）…")
    base_report = (
        build_report(inp, metrics, scenarios, chart_rel)
        if demo
        else build_generic_report(inp, metrics, scenarios, chart_rel, plan_summary=plan_summary)
    )

    # 6. Optional LLM narrative (summary / analysis / judgement only).
    if (use_llm or not demo) and available():
        emit("[llm] 调用 DeepSeek 重写结论摘要 / 分析性文字 / 综合判断（数字表格保持不变）…")
        try:
            report_md = generate_report(base_report, prompt)
            emit("[llm] 叙述层完成。")
        except Exception as exc:  # noqa: BLE001 - 限流/超时不该毁掉整份报告
            emit(f"[llm] 叙述层失败（{type(exc).__name__}: {exc}），已回退到确定性底稿。"
                 "多个同事同时使用时遇到限流属正常，底稿数字不受影响。")
            report_md = base_report
    else:
        report_md = base_report
        if (use_llm or not demo) and not available():
            emit("[llm] 未检测到 DEEPSEEK_API_KEY，已使用确定性模板输出。")

    report_path = out_dir / "report.md"
    report_path.write_text(report_md, encoding="utf-8")

    # 产出物：Word（标准库生成，必然可用）+ PDF（有 reportlab 运行时时产出）
    for fmt in ("docx", "pdf"):
        outcome = tools.call(
            "export_report", markdown=report_md,
            out_path=str(out_dir / f"report.{fmt}"), format=fmt, title=prompt[:60],
        )
        if outcome.get("ok"):
            info = outcome.get("result") or {}
            extra = ""
            if fmt == "pdf":
                extra = (f" / 字体 {info.get('font')}"
                         f"{'（已嵌入）' if info.get('font_embedded') else '（未嵌入，字距可能异常）'}")
            elif info.get("images"):
                extra = f" / 嵌入图 {info['images']} 张"
            emit(f"        已导出 report.{fmt}（{info.get('blocks')} 块 / {info.get('bytes')} 字节{extra}）")
        else:
            emit(f"        跳过 report.{fmt}：{outcome.get('error')}")

    emit(f"完成：{report_path.relative_to(out_dir.parent)}（{len(report_md)} 字符）")
    return report_path


def main() -> None:
    # ``--gui`` hands the (remaining) arguments straight to the GUI server, so
    # GUI-only flags such as ``--port`` are not rejected by this parser.
    if "--gui" in sys.argv[1:]:
        from comps_agent.gui import main as gui_main

        gui_main([a for a in sys.argv[1:] if a != "--gui"])
        return

    parser = argparse.ArgumentParser(description="Comps / peer analysis agent")
    parser.add_argument("prompt", nargs="?", default=DEFAULT_PROMPT, help="comps request")
    parser.add_argument("--out", default="output", help="output directory")
    parser.add_argument("--llm", action="store_true", help="use DeepSeek narrative when available")
    parser.add_argument("--demo", action="store_true",
                        help="run the canned offline demo report instead of analysing the request")
    parser.add_argument("--gui", action="store_true", help="launch the local web GUI instead of running once")
    parser.add_argument("--files", nargs="*", default=[],
                        help="目标公司提供的材料（公司介绍 / 业务说明等），先由模型解读")
    args = parser.parse_args()

    report_path = run(
        args.prompt,
        Path(args.out),
        use_llm=args.llm,
        demo=args.demo,
        files=[Path(p) for p in args.files],
    )
    print(f"Report written to {report_path.resolve()}")


if __name__ == "__main__":
    main()
