"""Web-facing session and background-job service for the research Agent."""

from __future__ import annotations

import secrets
import threading
import time
import re
import html
import hashlib
import base64
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

from . import documents, llm, mdrender, tools
from .agent_runtime import AgentRuntime
from .agent_service import ReportService, register_report_tools, set_report_service
from .agent_session import AgentSessionStore
from .mcp_client import MCPClient
from .mcp_finance import MCPFinanceService
from .mcp_tools import register_mcp_tools
from .peer_analysis import register_peer_analysis_tools
from .plan import parse as parse_plan


_PEER_REPORT_INTENT = re.compile(
    r"同行分析|同业分析|可比公司分析|同行比较|可比公司报告|竞品分析|竞争格局分析"
)
_MARKDOWN_IMAGE = re.compile(r"!\[[^\]]*\]\(([^)]+)\)")
LEGACY_CHART_ROOT = Path(__file__).resolve().parent.parent / "charts"


def agent_chat_payload(payload: dict) -> dict:
    session_id = str((payload or {}).get("session_id") or "").strip()
    message = str((payload or {}).get("message") or "").strip()
    if not session_id or not message:
        raise ValueError("session_id and message are required")
    return {"session_id": session_id, "message": message}


def peer_report_request(prompt: str, parse_fn=None):
    text = str(prompt or "").strip()
    if not text or not _PEER_REPORT_INTENT.search(text):
        return None
    parser = parse_fn or parse_plan
    plan = parser(text, use_llm=llm.available())
    target = plan.target.ticker or plan.target.name
    peers = [item.ticker or item.name for item in plan.peers]
    if not target or not peers:
        return None
    return {
        "target": target,
        "peers": peers,
        "sector": plan.sector,
        "prompt": text,
    }


@dataclass
class AgentJob:
    id: str
    session_id: str
    owner: str
    state: str = "queued"
    result: dict = field(default_factory=dict)
    error: str = ""
    created_at: float = field(default_factory=time.time)
    finished_at: float | None = None

    def snapshot(self) -> dict:
        return {
            "id": self.id,
            "session_id": self.session_id,
            "state": self.state,
            "result": self.result,
            "error": self.error,
            "created_at": self.created_at,
            "finished_at": self.finished_at,
        }


class AgentApiService:
    def __init__(
        self,
        session_root: str | Path,
        turn_runner=None,
        document_reader=None,
        context_builder=None,
    ) -> None:
        self.sessions = AgentSessionStore(session_root)
        self._turn_runner = turn_runner or self._default_turn
        self._document_reader = document_reader or documents.read_documents
        self._context_builder = context_builder or documents.build_payload
        self._jobs: dict[str, AgentJob] = {}
        self._lock = threading.RLock()

    def create_session(self, owner: str):
        return self.sessions.create(owner=owner)

    def get_session(self, session_id: str, owner: str) -> dict:
        session = self.sessions.load(session_id, owner=owner)
        self._materialize_legacy_charts(session)
        summary = session.summary()
        messages = [
            self._message_view(item, session) for item in session.messages
        ]
        artifacts = self._artifacts(session.directory)
        summary["messages"] = messages
        summary["artifacts"] = artifacts
        if not any(message.get("artifacts") for message in messages):
            attach = self._user_artifacts(artifacts)
            if attach:
                for message in reversed(messages):
                    if message.get("role") == "assistant":
                        message["artifacts"] = attach
                        break
        return summary

    def render_artifact(self, session_id: str, path: str, owner: str) -> str:
        session = self.sessions.load(session_id, owner=owner)
        relative = Path(str(path or ""))
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError("invalid artifact path")
        target = (session.directory / relative).resolve()
        try:
            target.relative_to(session.directory.resolve())
        except ValueError as exc:
            raise ValueError("invalid artifact path") from exc
        if not target.is_file():
            raise FileNotFoundError("artifact not found")
        if target.stat().st_size > 2 * 1024 * 1024:
            raise ValueError("artifact is too large to preview")
        resolver = self._image_resolver(session, target.parent)
        return mdrender.render(
            target.read_text(encoding="utf-8", errors="replace"),
            image_resolver=resolver,
        )

    def start_chat(
        self,
        session_id: str,
        message: str,
        owner: str,
        run_async: bool = True,
        uploads=None,
    ) -> AgentJob:
        session = self.sessions.load(session_id, owner=owner)
        message = str(message or "").strip()
        if not message:
            raise ValueError("message is required")
        job = AgentJob(
            id=secrets.token_hex(8),
            session_id=session.id,
            owner=str(owner),
        )
        with self._lock:
            self._jobs[job.id] = job
        if run_async:
            threading.Thread(
                target=self._execute,
                args=(job, session, message, uploads or []),
                daemon=True,
                name=f"agent-{job.id}",
            ).start()
        else:
            self._execute(job, session, message, uploads or [])
        return job

    def get_job(self, job_id: str, owner: str) -> AgentJob:
        with self._lock:
            job = self._jobs.get(str(job_id))
        if job is None:
            raise FileNotFoundError("unknown Agent job")
        if job.owner != str(owner):
            raise PermissionError("Agent job belongs to another browser session")
        return job

    def _execute(self, job: AgentJob, session, message: str, uploads=None) -> None:
        job.state = "running"
        try:
            attachments, context = self._prepare_uploads(session, uploads or [])
            result = self._turn_runner(
                session,
                message,
                context=context,
                attachments=attachments,
            )
            job.result = result if isinstance(result, dict) else {"answer": str(result)}
            job.state = "done"
        except Exception as exc:  # noqa: BLE001 - surfaced through polling API
            job.error = f"{type(exc).__name__}: {exc}"
            job.state = "error"
            session.update_state("error")
        finally:
            job.finished_at = time.time()

    def _prepare_uploads(self, session, uploads) -> tuple[list[dict], str]:
        if not uploads:
            return [], ""
        paths = []
        for name, data in uploads:
            path = session.save_upload(name, data)
            paths.append(path)
            session.append_event(
                "document_saved",
                f"保存附件 {path.name}",
                path=path.relative_to(session.directory).as_posix(),
            )
        docs = self._document_reader(
            paths,
            log=lambda text: session.append_event("document", str(text).strip()),
        )
        attachments = []
        for index, doc in enumerate(docs, start=1):
            meta = dict(doc.meta())
            match = next(
                (path for path in paths if path.name == doc.name),
                None,
            )
            if match is not None:
                meta["path"] = match.relative_to(session.directory).as_posix()
            attachments.append(meta)
            session.append_event(
                "document_parsed",
                f"{doc.name}：{'已解析' if doc.ok else '解析失败'}"
                + (f"（{doc.note}）" if doc.note else ""),
            )
            digest = hashlib.sha256(
                str(doc.name).encode("utf-8")
            ).hexdigest()[:12]
            safe = f"attachment-{index}-{digest}"
            session.save_artifact(
                "uploads",
                safe + "-parsed",
                {"meta": meta, "text": doc.text},
            )
        context = self._context_builder(docs)
        if not context:
            reasons = "；".join(
                f"{item.get('name')}：{item.get('note') or '没有可用文字'}"
                for item in attachments
            )
            context = "上传文件未能解析出可用文字。" + reasons
        return attachments, context

    def _default_turn(
        self,
        session,
        message: str,
        context: str = "",
        attachments=None,
    ) -> dict:
        tools.set_caller(session.id)
        tools.set_artifact_root(session.directory)
        client = MCPClient()
        register_mcp_tools(client)
        report_service = ReportService(MCPFinanceService(client), session)
        register_report_tools()
        register_peer_analysis_tools()
        set_report_service(report_service)
        try:
            routed = peer_report_request(message) if not context else None
            if routed:
                outcome = tools.call(
                    "run_peer_analysis",
                    target=routed["target"],
                    peers=routed["peers"],
                    sector=routed["sector"],
                    prompt=routed["prompt"],
                )
                result = outcome.get("result") if outcome.get("ok") else None
                if (
                    isinstance(result, dict)
                    and result.get("final_answer_mode") == "report"
                    and result.get("report_markdown")
                ):
                    session.append_message("user", message)
                    session.append_event("tool_started", "调用 run_peer_analysis")
                    session.append_event("tool_finished", "run_peer_analysis：完成")
                    session.append_message(
                        "assistant",
                        result["report_markdown"],
                        artifacts=result.get("artifacts") or [],
                    )
                    session.update_state("idle")
                    return {
                        "answer": result["report_markdown"],
                        "tool_calls": 1,
                        "stopped_reason": "report",
                        "events": list(session.events),
                    }
            return AgentRuntime(session).run(
                message,
                context=context,
                attachments=attachments or [],
            )
        finally:
            set_report_service(None)
            tools.set_artifact_root(None)

    @classmethod
    def _message_view(cls, item: dict, session) -> dict:
        message = dict(item)
        if message.get("role") == "assistant":
            message["content_html"] = mdrender.render(
                str(message.get("content") or ""),
                image_resolver=cls._image_resolver(
                    session, session.directory / "reports"
                ),
            )
        return message

    @staticmethod
    def _image_resolver(session, base_dir: Path):
        def resolve(src: str, alt: str) -> str:
            if src.startswith(("http://", "https://", "data:")):
                return (
                    f'<img src="{html.escape(src, quote=True)}" '
                    f'alt="{html.escape(alt, quote=True)}">'
                )
            target = (base_dir / src).resolve()
            if target.is_file() and target.suffix.lower() == ".svg":
                raw = target.read_bytes()
                lowered = raw.lower()
                if (
                    len(raw) <= 2 * 1024 * 1024
                    and b"<script" not in lowered
                    and b"foreignobject" not in lowered
                ):
                    encoded = base64.b64encode(raw).decode("ascii")
                    return (
                        f'<img src="data:image/svg+xml;base64,{encoded}" '
                        f'alt="{html.escape(alt, quote=True)}">'
                    )
            try:
                relative = target.relative_to(session.directory.resolve())
            except ValueError:
                relative = Path(src)
            url = (
                f"/api/agent/sessions/{quote(session.id)}/files/"
                + "/".join(quote(part) for part in relative.parts)
            )
            return (
                f'<img src="{html.escape(url, quote=True)}" '
                f'alt="{html.escape(alt, quote=True)}">'
            )
        return resolve

    @staticmethod
    def _materialize_legacy_charts(session) -> None:
        """Copy charts referenced by old answers from the former root folder."""

        target_root = session.directory / "reports" / "charts"
        for message in session.messages:
            if message.get("role") != "assistant":
                continue
            for match in _MARKDOWN_IMAGE.finditer(str(message.get("content") or "")):
                source = match.group(1).strip().split(maxsplit=1)[0].strip("<>")
                if not source.startswith("charts/"):
                    continue
                relative = Path(source)
                if len(relative.parts) != 2:
                    continue
                name = relative.parts[1]
                if name in {"", ".", ".."} or Path(name).name != name:
                    continue
                legacy = LEGACY_CHART_ROOT / name
                target = target_root / name
                if legacy.is_file() and not target.exists():
                    target_root.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(legacy, target)

    @staticmethod
    def _artifacts(directory: Path) -> list[dict]:
        out = []
        for namespace in ("raw", "datasets", "reports", "charts", "uploads"):
            root = directory / namespace
            if not root.is_dir():
                continue
            for path in sorted(root.rglob("*")):
                if not path.is_file():
                    continue
                out.append(
                    {
                        "path": path.relative_to(directory).as_posix(),
                        "bytes": path.stat().st_size,
                    }
                )
        return out

    @staticmethod
    def _user_artifacts(artifacts: list[dict]) -> list[dict]:
        out = []
        for item in artifacts:
            path = str(item.get("path") or "").replace("\\", "/")
            if (
                not path.startswith("uploads/")
                and (
                    path == "reports/report.md"
                    or path.startswith("reports/charts/")
                    or path.endswith("-tables.json")
                    or path.endswith("-structure.json")
                    or (
                        path.startswith("reports/")
                        and path.endswith((".docx", ".pdf"))
                    )
                )
            ):
                label = Path(path).name
                if path == "reports/report.md":
                    label = "Markdown 同行报告"
                elif path.endswith(".svg"):
                    label = {
                        "valuation.svg": "估值倍数柱状图",
                        "rule_of_40.svg": "增长与利润率柱状图",
                        "growth_valuation.svg": "增长-估值气泡图",
                    }.get(Path(path).name, Path(path).stem)
                out.append(
                    {
                        "label": label,
                        "path": path,
                        "bytes": item.get("bytes", 0),
                    }
                )
        return out
