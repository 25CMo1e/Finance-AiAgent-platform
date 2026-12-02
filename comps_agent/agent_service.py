"""Report orchestration for MCP-backed financial research."""

from __future__ import annotations

import dataclasses
import contextvars
import json
import re
import secrets
import time
from pathlib import Path

from . import export, tools
from .agent_session import AgentSession
from .charts import growth_valuation_bubble, rule_of_40_bars, valuation_bars
from .finance_math import build_comps_dataset, calculate_comps, latest_report_period
from .metrics import scenario_implied_values
from .models import Scenario
from .peer_tables import build_peer_structure, build_peer_tables
from .report import build_generic_report


_QUARTER_PREVIOUS = {
    "0630": "0331",
    "0930": "0630",
    "1231": "0930",
}
_REPORT_SERVICE: contextvars.ContextVar[ReportService | None] = contextvars.ContextVar(
    "agent_report_service", default=None
)


def comparison_periods(period: str) -> list[str]:
    period = str(period or "").replace("-", "")[:8]
    year = int(period[:4])
    monitor = period[4:]
    if monitor == "0331":
        previous_quarter = f"{year - 1}1231"
        prior_same_quarter = f"{year - 1}1231"
    else:
        previous_quarter = f"{year}{_QUARTER_PREVIOUS[monitor]}"
        prior_same_quarter = f"{year - 1}{_QUARTER_PREVIOUS[monitor]}"
    return [
        period,
        previous_quarter,
        f"{year - 1}1231",
        f"{year - 1}{monitor}",
        prior_same_quarter,
    ]


class ReportService:
    """Build deterministic comps reports from normalized MCP snapshots."""

    def __init__(self, finance, session: AgentSession) -> None:
        self.finance = finance
        self.session = session

    def fetch_comps_data(
        self,
        target: str,
        peers: list[str],
        period: str,
        trade_date: str,
    ) -> dict:
        resolved_target = self.finance.resolve_company(target)
        target_code = resolved_target.get("code") or target
        companies = []
        periods = comparison_periods(period)
        for role, raw in [("target", target)] + [("peer", item) for item in peers]:
            resolved = (
                resolved_target if role == "target"
                else self.finance.resolve_company(raw)
            )
            code = resolved.get("code") or raw
            snapshot = self.finance.fetch_snapshot(code, period, trade_date)
            period_values = {
                item: self.finance.fetch_period(code, item).get("fields") or {}
                for item in periods
            }
            companies.append(
                {
                    "role": role,
                    "code": code,
                    "name": snapshot.get("name") or resolved.get("name") or code,
                    "currency": snapshot.get("currency") or "USD",
                    "period": str(period).replace("-", "")[:8],
                    "trade_date": trade_date,
                    "periods": period_values,
                    "balance": snapshot.get("balance") or {},
                    "market": snapshot.get("market") or {},
                    "industry": snapshot.get("industry") or "",
                    "business": snapshot.get("business") or "",
                    "sources": list(snapshot.get("sources") or []),
                }
            )

        currencies = {item["currency"] for item in companies}
        fx = {}
        for currency in currencies:
            fx[currency] = self.finance.fetch_fx(currency, trade_date)
        return build_comps_dataset(companies, fx)

    def save_dataset(self, dataset: dict) -> dict:
        dataset_id = "comps-" + secrets.token_hex(4)
        path = self.session.save_artifact("datasets", dataset_id, dataset)
        return {"dataset_id": dataset_id, "dataset": str(path)}

    def generate(
        self,
        target: str,
        peers: list[str],
        prompt: str = "",
        period: str = "",
        trade_date: str = "",
        export: bool = False,
    ) -> dict:
        period = str(period or latest_report_period()).replace("-", "")[:8]
        trade_date = str(trade_date or time.strftime("%Y-%m-%d"))
        dataset = self.fetch_comps_data(target, peers, period, trade_date)
        calculated = calculate_comps(dataset)
        inp = calculated["analysis_input"]
        metrics = calculated["metrics"]
        inp.scenarios = self._scenarios(inp)
        scenarios = scenario_implied_values(inp)

        dataset_info = self.save_dataset(dataset)
        dataset_id = dataset_info["dataset_id"]
        dataset_path = Path(dataset_info["dataset"])
        calc_payload = {
            "metrics": metrics,
            "companies": [dataclasses.asdict(item) for item in inp.companies],
            "scenarios": scenarios,
            "missing_fx": dataset.get("missing_fx") or [],
            "dataset": dataset,
        }
        tables = build_peer_tables(calc_payload)
        structure = build_peer_structure(calc_payload, tables)
        calculated_path = self.session.save_artifact(
            "datasets", dataset_id + "-calculated", calc_payload
        )
        tables_path = self.session.save_artifact(
            "datasets", dataset_id + "-tables", tables
        )
        structure_path = self.session.save_artifact(
            "datasets", dataset_id + "-structure", structure
        )

        report_dir = self.session.directory / "reports"
        charts_dir = report_dir / "charts"
        charts_dir.mkdir(parents=True, exist_ok=True)
        chart_files = {
            "valuation": valuation_bars(metrics["rows"], charts_dir / "valuation.svg"),
            "rule40": rule_of_40_bars(metrics["rows"], charts_dir / "rule_of_40.svg"),
            "bubble": growth_valuation_bubble(
                metrics["rows"], charts_dir / "growth_valuation.svg"
            ),
        }
        chart_rel = {key: f"charts/{value.name}" for key, value in chart_files.items()}
        summary = (
            f"目标：{inp.target_name}；可比组："
            + "、".join(item.name for item in inp.companies[1:])
            + f"；报告期：{period}；交易日：{trade_date}"
        )
        markdown = build_generic_report(
            inp,
            metrics,
            scenarios,
            chart_rel,
            plan_summary=summary,
        )
        details = (
            "\n\n## 同行比较明细表\n\n"
            + tables["scope_table"]
            + "\n\n"
            + tables["valuation_table"]
            + "\n\n"
            + tables["operating_table"]
            + "\n\n"
            + tables["data_quality_table"]
            + "\n\n"
            + structure["markdown"]
        )
        marker = "\n\n## 私有 / 并购估值锚点"
        if marker in markdown:
            markdown = markdown.replace(marker, details + marker, 1)
        else:
            markdown += details
        report_path = report_dir / f"{dataset_id}.md"
        report_path.write_text(markdown, encoding="utf-8")
        latest_report = report_dir / "report.md"
        latest_report.write_text(markdown, encoding="utf-8")

        result = {
            "status": "ok",
            "dataset": str(dataset_path),
            "dataset_id": dataset_id,
            "calculated": str(calculated_path),
            "tables_path": str(tables_path),
            "structure_path": str(structure_path),
            "report_md": str(report_path),
            "report_latest": str(latest_report),
            "report_markdown": markdown,
            "tables": tables,
            "structure": structure,
            "final_answer_mode": "report",
            "metrics": metrics,
            "companies": [dataclasses.asdict(item) for item in inp.companies],
            "scenarios": scenarios,
        }
        if export:
            result.update(self.export(str(report_path), formats=("docx", "pdf")))
        artifacts = [
            {
                "label": "Markdown 同行报告",
                "kind": "markdown",
                "path": latest_report.relative_to(self.session.directory).as_posix(),
            },
            {
                "label": "同行数据表",
                "kind": "json",
                "path": tables_path.relative_to(self.session.directory).as_posix(),
            },
        ]
        chart_labels = {
            "valuation": "估值倍数柱状图",
            "rule40": "增长与利润率柱状图",
            "bubble": "增长-估值气泡图",
        }
        for kind, path in chart_files.items():
            if path.is_file() and path.read_text(encoding="utf-8").strip():
                artifacts.append(
                    {
                        "label": chart_labels[kind],
                        "kind": "svg",
                        "path": path.relative_to(self.session.directory).as_posix(),
                    }
                )
        if export:
            for fmt in ("docx", "pdf"):
                path = report_path.with_suffix("." + fmt)
                if path.is_file():
                    artifacts.append(
                        {
                            "label": "Word 报告" if fmt == "docx" else "PDF 报告",
                            "kind": fmt,
                            "path": path.relative_to(self.session.directory).as_posix(),
                        }
                    )
        result["artifacts"] = artifacts
        return result

    def export(self, report_md: str, formats=("docx",)) -> dict:
        source = Path(report_md)
        if not source.is_file():
            raise FileNotFoundError(source)
        markdown = source.read_text(encoding="utf-8")
        out = {}
        for fmt in formats:
            path = source.with_suffix("." + str(fmt).lstrip("."))
            info = export.export(
                markdown,
                path,
                fmt=fmt,
                title=source.stem,
                base_dir=source.parent,
            )
            out[str(fmt).lstrip(".")] = info["path"]
        return out

    def query_result(self, dataset_id: str) -> dict:
        return self.load_result(dataset_id)

    def load_result(self, dataset_id: str) -> dict:
        safe = str(dataset_id or "").strip()
        if not safe or not re.fullmatch(r"[A-Za-z0-9_.-]+", safe):
            raise ValueError("invalid dataset id")
        path = self.session.directory / "datasets" / f"{safe}-calculated.json"
        if not path.is_file():
            raise FileNotFoundError(path)
        return json.loads(path.read_text(encoding="utf-8"))

    def tables_for(self, dataset_id: str) -> dict:
        safe = str(dataset_id or "").strip()
        if not safe or not re.fullmatch(r"[A-Za-z0-9_.-]+", safe):
            raise ValueError("invalid dataset id")
        path = self.session.directory / "datasets" / f"{safe}-tables.json"
        if not path.is_file():
            raise FileNotFoundError(path)
        return json.loads(path.read_text(encoding="utf-8"))

    def structure_for(self, dataset_id: str) -> dict:
        safe = str(dataset_id or "").strip()
        if not safe or not re.fullmatch(r"[A-Za-z0-9_.-]+", safe):
            raise ValueError("invalid dataset id")
        path = self.session.directory / "datasets" / f"{safe}-structure.json"
        if not path.is_file():
            raise FileNotFoundError(path)
        return json.loads(path.read_text(encoding="utf-8"))

    def report_for(self, dataset_id: str) -> Path:
        safe = str(dataset_id or "").strip()
        if not safe or not re.fullmatch(r"[A-Za-z0-9_.-]+", safe):
            raise ValueError("invalid dataset id")
        path = self.session.directory / "reports" / f"{safe}.md"
        if not path.is_file():
            raise FileNotFoundError(path)
        return path

    def charts_for(self, dataset_id: str, chart_types=None) -> dict:
        calculated = self.load_result(dataset_id)
        rows = (calculated.get("metrics") or {}).get("rows") or []
        builders = {
            "valuation": (
                "估值倍数柱状图",
                lambda path: valuation_bars(rows, path),
            ),
            "rule40": (
                "增长与利润率柱状图",
                lambda path: rule_of_40_bars(rows, path),
            ),
            "bubble": (
                "增长-估值气泡图",
                lambda path: growth_valuation_bubble(rows, path),
            ),
        }
        requested = list(chart_types or builders)
        unknown = [kind for kind in requested if kind not in builders]
        if unknown:
            raise ValueError("unknown chart types: " + ", ".join(unknown))
        chart_dir = self.session.directory / "reports" / "charts"
        chart_dir.mkdir(parents=True, exist_ok=True)
        charts = []
        markdown = []
        for kind in requested:
            label, builder = builders[kind]
            path = builder(chart_dir / f"{dataset_id}-{kind}.svg")
            if not path.is_file() or not path.read_text(encoding="utf-8").strip():
                continue
            relative = path.relative_to(self.session.directory).as_posix()
            item = {
                "kind": kind,
                "label": label,
                "path": str(path),
                "artifact_path": relative,
                "markdown": f"![{label}]({relative})",
            }
            charts.append(item)
            markdown.append(item["markdown"])
        return {
            "dataset_id": dataset_id,
            "charts": charts,
            "markdown": "\n\n".join(markdown),
        }

    @staticmethod
    def _scenarios(inp) -> list[Scenario]:
        target = inp.companies[0]
        base = target.ev_revenue
        if base is None:
            peers = [
                item.ev_revenue for item in inp.companies[1:]
                if item.ev_revenue is not None
            ]
            if peers:
                peers.sort()
                base = peers[len(peers) // 2]
        if base is None:
            return []
        base = round(base, 1)
        return [
            Scenario("悲观 · 估值下修", round(base * 0.7, 1), "向同业下沿收敛"),
            Scenario("中性 · 小幅调整", round(base * 0.85, 1), "向同业中位数靠拢"),
            Scenario("当前定价", base, "当前 MCP 数据计算值"),
            Scenario("乐观 · 溢价扩张", round(base * 1.25, 1), "增长与利润率超预期"),
        ]


def set_report_service(service: ReportService | None) -> None:
    _REPORT_SERVICE.set(service)


def current_report_service() -> ReportService:
    service = _REPORT_SERVICE.get()
    if service is None:
        raise RuntimeError("report service is not configured for this Agent session")
    return service


def _current_service() -> ReportService:
    return current_report_service()


def register_report_tools() -> None:
    if tools.get("generate_comps_report") is None:
        tools.register(
            tools.Tool(
                name="generate_comps_report",
                title="生成同行比较报告",
                description=(
                    "使用同花顺 MCP 数据生成确定性同行比较报告。"
                    "数字由项目计算，不执行模型算术。"
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "target": {"type": "string"},
                        "peers": {"type": "array", "items": {"type": "string"}},
                        "prompt": {"type": "string"},
                        "period": {"type": "string"},
                        "trade_date": {"type": "string"},
                    },
                    "required": ["target", "peers"],
                },
                handler=lambda target, peers, prompt="", period="", trade_date="":
                __import__(
                    "comps_agent.peer_analysis",
                    fromlist=["PeerAnalysisSkills"],
                ).PeerAnalysisSkills(_current_service()).run_peer_analysis(
                    target=target,
                    peers=peers,
                    prompt=prompt,
                    period=period,
                    trade_date=trade_date,
                ),
                read_only=False,
                source="comps_agent/agent_service.py",
                tags=("报告", "MCP"),
            )
        )
    if tools.get("query_comps_result") is None:
        tools.register(
            tools.Tool(
                name="query_comps_result",
                title="查询已计算的同行比较结果",
                description="按 dataset_id 读取当前会话中已经计算的指标和情景。",
                parameters={
                    "type": "object",
                    "properties": {"dataset_id": {"type": "string"}},
                    "required": ["dataset_id"],
                },
                handler=lambda dataset_id: _current_service().query_result(dataset_id),
                source="comps_agent/agent_service.py",
                tags=("报告", "MCP"),
            )
        )
