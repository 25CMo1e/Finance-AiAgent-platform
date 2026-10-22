"""Web-facing session and background-job service for the research Agent."""

from __future__ import annotations

import secrets
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import mdrender, tools
from .agent_runtime import AgentRuntime
from .agent_service import ReportService, register_report_tools, set_report_service
from .agent_session import AgentSessionStore
from .mcp_client import MCPClient
from .mcp_finance import MCPFinanceService
from .mcp_tools import register_mcp_tools
from .peer_analysis import register_peer_analysis_tools


def agent_chat_payload(payload: dict) -> dict:
    session_id = str((payload or {}).get("session_id") or "").strip()
    message = str((payload or {}).get("message") or "").strip()
    if not session_id or not message:
        raise ValueError("session_id and message are required")
    return {"session_id": session_id, "message": message}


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
    ) -> None:
        self.sessions = AgentSessionStore(session_root)
        self._turn_runner = turn_runner or self._default_turn
        self._jobs: dict[str, AgentJob] = {}
        self._lock = threading.RLock()

    def create_session(self, owner: str):
        return self.sessions.create(owner=owner)

    def get_session(self, session_id: str, owner: str) -> dict:
        session = self.sessions.load(session_id, owner=owner)
        summary = session.summary()
        summary["messages"] = [
            self._message_view(item) for item in session.messages
        ]
        summary["artifacts"] = self._artifacts(session.directory)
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
        return mdrender.render(target.read_text(encoding="utf-8", errors="replace"))

    def start_chat(
        self,
        session_id: str,
        message: str,
        owner: str,
        run_async: bool = True,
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
                args=(job, session, message),
                daemon=True,
                name=f"agent-{job.id}",
            ).start()
        else:
            self._execute(job, session, message)
        return job

    def get_job(self, job_id: str, owner: str) -> AgentJob:
        with self._lock:
            job = self._jobs.get(str(job_id))
        if job is None:
            raise FileNotFoundError("unknown Agent job")
        if job.owner != str(owner):
            raise PermissionError("Agent job belongs to another browser session")
        return job

    def _execute(self, job: AgentJob, session, message: str) -> None:
        job.state = "running"
        try:
            result = self._turn_runner(session, message)
            job.result = result if isinstance(result, dict) else {"answer": str(result)}
            job.state = "done"
        except Exception as exc:  # noqa: BLE001 - surfaced through polling API
            job.error = f"{type(exc).__name__}: {exc}"
            job.state = "error"
            session.update_state("error")
        finally:
            job.finished_at = time.time()

    def _default_turn(self, session, message: str) -> dict:
        tools.set_caller(session.id)
        client = MCPClient()
        register_mcp_tools(client)
        report_service = ReportService(MCPFinanceService(client), session)
        register_report_tools()
        register_peer_analysis_tools()
        set_report_service(report_service)
        try:
            return AgentRuntime(session).run(message)
        finally:
            set_report_service(None)

    @staticmethod
    def _message_view(item: dict) -> dict:
        message = dict(item)
        if message.get("role") == "assistant":
            message["content_html"] = mdrender.render(
                str(message.get("content") or "")
            )
        return message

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
                        "path": str(path.relative_to(directory)),
                        "bytes": path.stat().st_size,
                    }
                )
        return out
