"""Python client for the installed iFinD MCP Skill.

The official Skill owns authentication and the MCP wire protocol. This module
only invokes its fixed Node bridge, validates the envelope, and exposes a small
Python API to the rest of the application.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path


SERVER_TYPES = (
    "stock",
    "fund",
    "edb",
    "news",
    "bond",
    "global_stock",
    "index",
    "future",
    "law",
)


class MCPError(RuntimeError):
    """An MCP transport, authentication, or tool-call failure."""

    def __init__(self, message: str, status_code: int | None = None, raw=None):
        super().__init__(message)
        self.status_code = status_code
        self.raw = raw


class MCPClient:
    """Small subprocess adapter around the official Skill package."""

    def __init__(
        self,
        skill_dir: str | Path | None = None,
        bridge_path: str | Path | None = None,
        timeout: int = 60,
    ) -> None:
        default_skill = Path.home() / ".codex" / "skills" / "ifind-finance-data"
        self.skill_dir = Path(
            skill_dir or os.environ.get("IFIND_MCP_SKILL_DIR") or default_skill
        ).expanduser()
        self.bridge_path = Path(
            bridge_path or Path(__file__).with_name("mcp_bridge.js")
        ).expanduser()
        self.timeout = timeout

    def _run(self, request: dict, timeout: int | None = None) -> dict:
        env = dict(os.environ)
        env["IFIND_MCP_SKILL_DIR"] = str(self.skill_dir)
        try:
            proc = subprocess.run(
                ["node", str(self.bridge_path)],
                input=json.dumps(request, ensure_ascii=False),
                capture_output=True,
                text=True,
                timeout=timeout or self.timeout,
                env=env,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise MCPError(f"MCP request timed out after {exc.timeout}s") from exc
        except (OSError, ValueError) as exc:
            raise MCPError(f"MCP bridge unavailable: {exc}") from exc

        if proc.returncode != 0:
            message = (proc.stderr or proc.stdout or "").strip()
            raise MCPError(message or f"MCP bridge exited with {proc.returncode}")
        try:
            result = json.loads(proc.stdout)
        except (TypeError, ValueError) as exc:
            raise MCPError(
                f"invalid MCP bridge output: {(proc.stdout or '')[:200]}"
            ) from exc
        if not isinstance(result, dict):
            raise MCPError("invalid MCP bridge output: expected a JSON object")
        if not result.get("ok"):
            raise MCPError(
                str(result.get("error") or "MCP call failed"),
                status_code=result.get("status_code"),
                raw=result,
            )
        return result

    def list_tools(self, server_type: str, timeout: int = 60) -> list[dict]:
        if server_type not in SERVER_TYPES:
            raise MCPError(f"unknown MCP server type: {server_type}")
        result = self._run(
            {"mode": "list_tools", "server_type": server_type},
            timeout=timeout,
        )
        tools = (
            (result.get("data") or {})
            .get("result", {})
            .get("tools")
        )
        if not isinstance(tools, list):
            raise MCPError("invalid tools/list response", raw=result)
        return tools

    def call_tool(
        self,
        server_type: str,
        tool_name: str,
        params: dict,
        timeout: int = 60,
    ) -> dict:
        if server_type not in SERVER_TYPES:
            raise MCPError(f"unknown MCP server type: {server_type}")
        if not isinstance(tool_name, str) or not tool_name.strip():
            raise MCPError("tool_name is required")
        if not isinstance(params, dict):
            raise MCPError("MCP tool params must be an object")
        return self._run(
            {
                "mode": "call",
                "server_type": server_type,
                "tool_name": tool_name,
                "params": params,
            },
            timeout=timeout,
        )

    def status(self) -> dict:
        """Return a compact view of the tools exposed by each MCP service."""

        services = {}
        for server_type in SERVER_TYPES:
            try:
                tools = self.list_tools(server_type)
                services[server_type] = {
                    "ok": True,
                    "tools": [tool.get("name") for tool in tools],
                }
            except MCPError as exc:
                services[server_type] = {
                    "ok": False,
                    "error": str(exc),
                    "tools": [],
                }
        return {
            "ok": any(item["ok"] for item in services.values()),
            "skill_dir": str(self.skill_dir),
            "services": services,
        }
