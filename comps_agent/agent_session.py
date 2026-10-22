"""Persistent storage for financial research Agent conversations."""

from __future__ import annotations

import json
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ROOT = ROOT / "output" / "agent_sessions"
SESSION_ID = re.compile(r"^[a-f0-9]{12}$")
SAFE_NAME = re.compile(r"^[A-Za-z0-9_.-]+$")
NAMESPACES = {"raw", "datasets", "reports", "charts", "uploads"}


def _atomic_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temp.replace(path)


def _append_jsonl(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(payload, ensure_ascii=False) + "\n")


@dataclass
class AgentSession:
    id: str
    root: Path
    state: str = "idle"
    created_at: str = ""
    current_goal: str = ""
    owner: str = ""
    messages: list[dict] = field(default_factory=list)
    events: list[dict] = field(default_factory=list)
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)

    @property
    def directory(self) -> Path:
        return self.root / self.id

    def update_state(self, state: str, **fields) -> None:
        with self._lock:
            self.state = str(state)
            if "current_goal" in fields:
                self.current_goal = str(fields["current_goal"] or "")
            _atomic_json(
                self.directory / "session.json",
                {
                    "id": self.id,
                    "state": self.state,
                    "created_at": self.created_at,
                    "current_goal": self.current_goal,
                    "owner": self.owner,
                },
            )

    def append_message(self, role: str, content: str, **fields) -> dict:
        record = {
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "role": str(role),
            "content": str(content or ""),
            **fields,
        }
        with self._lock:
            self.messages.append(record)
            _append_jsonl(self.directory / "messages.jsonl", record)
        return record

    def append_event(self, kind: str, summary: str, **fields) -> dict:
        record = {
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "kind": str(kind),
            "summary": str(summary or ""),
            **fields,
        }
        with self._lock:
            self.events.append(record)
            _append_jsonl(self.directory / "events.jsonl", record)
        return record

    def save_artifact(self, namespace: str, call_id: str, payload: Any) -> Path:
        if namespace not in NAMESPACES:
            raise ValueError(f"invalid artifact namespace: {namespace}")
        if not SAFE_NAME.fullmatch(call_id or "") or call_id in {".", ".."}:
            raise ValueError("invalid artifact name")
        path = self.directory / namespace / f"{call_id}.json"
        with self._lock:
            _atomic_json(path, payload)
        return path

    def save_upload(self, name: str, data: bytes) -> Path:
        safe = Path(str(name or "")).name
        safe = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff._()\[\] -]+", "_", safe).strip(" .")
        safe = safe or "upload"
        directory = self.directory / "uploads"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / safe
        stem, suffix = path.stem, path.suffix
        number = 2
        while path.exists():
            path = directory / f"{stem}-{number}{suffix}"
            number += 1
        path.write_bytes(data)
        return path

    def summary(self) -> dict:
        return {
            "id": self.id,
            "state": self.state,
            "created_at": self.created_at,
            "current_goal": self.current_goal,
            "owner": self.owner,
            "messages": self.messages,
            "events": self.events,
        }


class AgentSessionStore:
    def __init__(self, root: str | Path = DEFAULT_ROOT) -> None:
        self.root = Path(root).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def create(self, owner: str = "") -> AgentSession:
        session_id = secrets.token_hex(6)
        directory = self.root / session_id
        directory.mkdir(mode=0o700, parents=False, exist_ok=False)
        created_at = time.strftime("%Y-%m-%d %H:%M:%S")
        _atomic_json(
            directory / "session.json",
            {
                "id": session_id,
                "state": "idle",
                "created_at": created_at,
                "current_goal": "",
                "owner": str(owner or ""),
            },
        )
        return AgentSession(
            id=session_id,
            root=self.root,
            state="idle",
            created_at=created_at,
            owner=str(owner or ""),
        )

    def load(self, session_id: str, owner: str | None = None) -> AgentSession:
        session_id = str(session_id or "")
        if not SESSION_ID.fullmatch(session_id):
            raise ValueError("invalid session id")
        directory = self.root / session_id
        state_path = directory / "session.json"
        if not state_path.is_file():
            raise FileNotFoundError(f"unknown session: {session_id}")
        state = json.loads(state_path.read_text(encoding="utf-8"))
        saved_owner = str(state.get("owner") or "")
        if owner is not None and saved_owner and saved_owner != str(owner):
            raise PermissionError("session belongs to another browser session")
        messages = self._read_jsonl(directory / "messages.jsonl")
        events = self._read_jsonl(directory / "events.jsonl")
        return AgentSession(
            id=session_id,
            root=self.root,
            state=str(state.get("state") or "idle"),
            created_at=str(state.get("created_at") or ""),
            current_goal=str(state.get("current_goal") or ""),
            owner=saved_owner,
            messages=messages,
            events=events,
        )

    @staticmethod
    def _read_jsonl(path: Path) -> list[dict]:
        if not path.is_file():
            return []
        out = []
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict):
                out.append(item)
        return out
