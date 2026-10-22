"""Business-level peer-analysis Skills exposed to the financial research Agent."""

from __future__ import annotations

from . import tools
from .agent_service import ReportService, current_report_service


class PeerAnalysisSkills:
    def __init__(self, service: ReportService) -> None:
        self.service = service

    def resolve_peer_set(
        self,
        target: str,
        sector: str = "",
        candidate_peers: list[str] | None = None,
    ) -> dict:
        resolved_target = self.service.finance.resolve_company(target)
        if not resolved_target.get("code"):
            raise ValueError(f"无法识别目标公司：{target}")
        peers = []
        excluded = []
        for candidate in candidate_peers or []:
            resolved = self.service.finance.resolve_company(candidate)
            if resolved.get("code"):
                peers.append(resolved)
            else:
                excluded.append({"input": candidate, "reason": "MCP 无法识别代码"})
        return {
            "target": resolved_target,
            "sector": sector,
            "peers": peers,
            "excluded": excluded,
            "warnings": (
                [] if peers else ["未提供可识别的候选可比公司，请先通过 MCP 选股或资料工具确认"]
            ),
        }

    def fetch_peer_dataset(
        self,
        target: str,
        peers: list[str],
        period: str = "",
        trade_date: str = "",
    ) -> dict:
        dataset = self.service.fetch_comps_data(
            target=target,
            peers=peers,
            period=period,
            trade_date=trade_date,
        )
        return self.service.save_dataset(dataset)

    def build_peer_tables(self, dataset_id: str) -> dict:
        return self.service.tables_for(dataset_id)

    def analyze_peer_structure(self, dataset_id: str) -> dict:
        return self.service.structure_for(dataset_id)

    def build_peer_charts(self, dataset_id: str, chart_types=None) -> dict:
        return self.service.charts_for(dataset_id, chart_types)

    def run_peer_analysis(
        self,
        target: str,
        peers: list[str] | None = None,
        sector: str = "",
        prompt: str = "",
        period: str = "",
        trade_date: str = "",
    ) -> dict:
        resolved = self.resolve_peer_set(
            target,
            sector=sector,
            candidate_peers=peers or [],
        )
        peer_codes = [item["code"] for item in resolved["peers"]]
        if not peer_codes:
            raise ValueError("；".join(resolved["warnings"]))
        result = self.service.generate(
            target=resolved["target"]["code"],
            peers=peer_codes,
            prompt=prompt,
            period=period,
            trade_date=trade_date,
        )
        result["resolved_scope"] = resolved
        return result

    def export_peer_report(
        self,
        dataset_id: str,
        formats=("docx",),
    ) -> dict:
        return self.service.export(
            str(self.service.report_for(dataset_id)),
            formats=tuple(formats or ("docx",)),
        )


def _skills() -> PeerAnalysisSkills:
    return PeerAnalysisSkills(current_report_service())


def register_peer_analysis_tools() -> None:
    specs = [
        tools.Tool(
            name="resolve_peer_set",
            title="确认可比公司组",
            description="确认目标和候选公司的 MCP 代码，输出可比组、排除项和理由。",
            parameters={
                "type": "object",
                "properties": {
                    "target": {"type": "string"},
                    "sector": {"type": "string"},
                    "candidate_peers": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["target"],
            },
            handler=lambda target, sector="", candidate_peers=None:
            _skills().resolve_peer_set(target, sector, candidate_peers),
            source="comps_agent/peer_analysis.py",
            tags=("业务Skill", "同行比较"),
        ),
        tools.Tool(
            name="fetch_peer_dataset",
            title="取同行比较数据集",
            description="通过 MCP 获取标准化同业财务、行情和行业数据，并保存 dataset_id。",
            parameters={
                "type": "object",
                "properties": {
                    "target": {"type": "string"},
                    "peers": {"type": "array", "items": {"type": "string"}},
                    "period": {"type": "string"},
                    "trade_date": {"type": "string"},
                },
                "required": ["target", "peers"],
            },
            handler=lambda target, peers, period="", trade_date="":
            _skills().fetch_peer_dataset(target, peers, period, trade_date),
            source="comps_agent/peer_analysis.py",
            tags=("业务Skill", "同行比较"),
        ),
        tools.Tool(
            name="build_peer_tables",
            title="制作同行比较表格",
            description="从已计算数据集生成可比组、估值、经营质量和数据质量表。",
            parameters={
                "type": "object",
                "properties": {"dataset_id": {"type": "string"}},
                "required": ["dataset_id"],
            },
            handler=lambda dataset_id: _skills().build_peer_tables(dataset_id),
            source="comps_agent/peer_analysis.py",
            tags=("业务Skill", "同行比较", "表格"),
        ),
        tools.Tool(
            name="analyze_peer_structure",
            title="梳理同行分析架构",
            description="按固定七段结构输出行业价值链、可比组、估值、盈利、风险、数据质量和定位。",
            parameters={
                "type": "object",
                "properties": {"dataset_id": {"type": "string"}},
                "required": ["dataset_id"],
            },
            handler=lambda dataset_id: _skills().analyze_peer_structure(dataset_id),
            source="comps_agent/peer_analysis.py",
            tags=("业务Skill", "同行比较", "架构"),
        ),
        tools.Tool(
            name="build_peer_charts",
            title="制作同行比较图表",
            description="从已计算数据集生成估值柱状图、增长利润率柱状图和增长估值气泡图。",
            parameters={
                "type": "object",
                "properties": {
                    "dataset_id": {"type": "string"},
                    "chart_types": {
                        "type": "array",
                        "items": {
                            "type": "string",
                            "enum": ["valuation", "rule40", "bubble"],
                        },
                    },
                },
                "required": ["dataset_id"],
            },
            handler=lambda dataset_id, chart_types=None:
            _skills().build_peer_charts(dataset_id, chart_types),
            read_only=False,
            source="comps_agent/peer_analysis.py",
            tags=("业务Skill", "同行比较", "图表"),
        ),
        tools.Tool(
            name="run_peer_analysis",
            title="一键同行比较",
            description="确认可比组、取数、计算、制表、架构分析和固定报告一次完成。",
            parameters={
                "type": "object",
                "properties": {
                    "target": {"type": "string"},
                    "peers": {"type": "array", "items": {"type": "string"}},
                    "sector": {"type": "string"},
                    "prompt": {"type": "string"},
                    "period": {"type": "string"},
                    "trade_date": {"type": "string"},
                },
                "required": ["target"],
            },
            handler=lambda target, peers=None, sector="", prompt="", period="",
            trade_date="": _skills().run_peer_analysis(
                target, peers, sector, prompt, period, trade_date
            ),
            read_only=False,
            source="comps_agent/peer_analysis.py",
            tags=("业务Skill", "同行比较", "报告"),
        ),
        tools.Tool(
            name="export_peer_report",
            title="导出同行比较报告",
            description="按 dataset_id 将同行比较报告导出为 Word/PDF。",
            parameters={
                "type": "object",
                "properties": {
                    "dataset_id": {"type": "string"},
                    "formats": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["dataset_id"],
            },
            handler=lambda dataset_id, formats=("docx",):
            _skills().export_peer_report(dataset_id, formats),
            read_only=False,
            source="comps_agent/peer_analysis.py",
            tags=("业务Skill", "同行比较", "导出"),
        ),
    ]
    for spec in specs:
        if tools.get(spec.name) is None:
            tools.register(spec)
