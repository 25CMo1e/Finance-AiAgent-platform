"""Register iFinD MCP tools in the project's shared tool registry."""

from __future__ import annotations

import threading

from . import tools
from .mcp_client import SERVER_TYPES


MCP_SERVER_TYPES = SERVER_TYPES

AGENT_LOCAL_TOOLS = {
    "read_document",
    "kb_search",
    "write_table",
    "make_chart",
    "generate_comps_report",
    "resolve_peer_set",
    "fetch_peer_dataset",
    "build_peer_tables",
    "analyze_peer_structure",
    "build_peer_charts",
    "run_peer_analysis",
    "export_peer_report",
    "query_comps_result",
    "export_report",
}

_REGISTER_LOCK = threading.Lock()
_REGISTERED: set[str] = set()


def register_mcp_tools(client, server_types=MCP_SERVER_TYPES) -> int:
    """Discover and register MCP tools, returning the number newly added."""

    added = 0
    with _REGISTER_LOCK:
        for server_type in server_types:
            for item in client.list_tools(server_type):
                name = str(item.get("name") or "").strip()
                if not name:
                    continue
                existing = tools.get(name)
                if existing is not None:
                    if "MCP" in existing.tags:
                        _REGISTERED.add(name)
                    continue
                _REGISTERED.discard(name)
                tools.register(
                    tools.Tool(
                        name=name,
                        title=name,
                        description=str(item.get("description") or name),
                        parameters=item.get("inputSchema")
                        or {"type": "object", "properties": {}},
                        handler=(
                            lambda _server=server_type, _name=name, **kwargs:
                            client.call_tool(_server, _name, kwargs)
                        ),
                        source="同花顺 MCP",
                        tags=("MCP", "数据源"),
                    )
                )
                _REGISTERED.add(name)
                added += 1
    return added


def agent_tool_names() -> set[str]:
    """Return the tools exposed to the financial research Agent."""

    mcp_names = {
        item.name for item in tools.all_tools()
        if "MCP" in item.tags
    }
    return mcp_names | AGENT_LOCAL_TOOLS
