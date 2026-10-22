# Financial Research Agent Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build a single financial research Agent that controls read-only MCP tools, answers follow-up questions, performs deterministic financial calculations, and generates peer-comparison reports on demand.

**Architecture:** The Agent runtime owns a bounded tool-calling loop between the existing model client and the tool registry. MCP calls are bridged to the installed official `ifind-finance-data` Skill; all financial formulas and report numbers remain in deterministic Python tools. A new chat workspace, persistent sessions, and background jobs expose the Agent through the existing web application.

**Tech Stack:** Python 3.9 standard library, Node.js >= 14, official `ifind-finance-data` Skill, existing `unittest` suite, existing vanilla JavaScript web UI.

**Spec:** `docs/superpowers/specs/2026-10-22-financial-research-agent-design.md`

## Global Constraints

- MCP is the only external financial data source.
- Do not add a third-party Python dependency.
- The Agent may execute at most 8 tool calls per user message.
- A single tool call defaults to a 60-second timeout.
- Tool results sent back to the model are limited to about 12,000 characters; full results are saved under the session directory.
- Financial calculations must come from deterministic Python functions, never model arithmetic.
- MCP secrets must not appear in source, tests, git, session files, audit logs, or model context.
- Existing fixed-pipeline regression coverage remains usable until the MCP replacement passes integration tests.
- All Agent tools are read-only except explicit report export.
- Use the existing `unittest` framework and run tests with `.venv/bin/python -m unittest ... -v`.
- Keep commits small and limited to the files named by each task.

---

## File Map

### New files

- `comps_agent/mcp_bridge.js` - fixed Node entry point around the official Skill.
- `comps_agent/mcp_client.py` - Python subprocess bridge, timeouts, and MCP errors.
- `comps_agent/mcp_parser.py` - MCP envelope, Markdown table, and Chinese unit parsing.
- `comps_agent/mcp_tools.py` - dynamic registration of MCP `tools/list` schemas.
- `comps_agent/agent_session.py` - persistent session and artifact storage.
- `comps_agent/agent_runtime.py` - bounded model/tool decision loop.
- `comps_agent/mcp_finance.py` - MCP-only company resolution and normalized financial snapshots.
- `comps_agent/finance_math.py` - TTM and peer-comparison calculations.
- `comps_agent/agent_service.py` - report tool and background Agent jobs.
- `tests/test_mcp_client.py`
- `tests/test_mcp_parser.py`
- `tests/test_mcp_tools.py`
- `tests/test_agent_session.py`
- `tests/test_llm_tool_calls.py`
- `tests/test_agent_runtime.py`
- `tests/test_mcp_finance.py`
- `tests/test_finance_math.py`
- `tests/test_agent_service.py`
- `tests/test_agent_api.py`
- `tests/test_agent_ui.mjs`

### Modified files

- `comps_agent/llm.py` - add OpenAI-compatible tool-calling request/response path.
- `comps_agent/tools.py` - support dynamic MCP registration and Agent-only filtering.
- `comps_agent/gui.py` - Agent session, chat, events, and report endpoints.
- `comps_agent/webui/index.html` - new “金融研究 Agent” tab and chat UI.
- `comps_agent/models.py` - normalized data fields only if the existing model is insufficient.
- `comps_agent/report.py` - source labels and MCP-only report wording.
- `agent.py` - route report generation through the new MCP report service.
- `README.md`, `ROADMAP.md` - document the Agent and MCP-only data path.

### Removed after MCP-only integration passes

- `comps_agent/westock.py`
- `comps_agent/ifind.py`
- `comps_agent/web.py`
- `tests/test_ifind.py`
- `tests/ifind_live_smoke.py`

The old files stay in place until Task 11 verifies the new path end to end.

---

### Task 1: MCP Bridge and Python Client

**Files:**
- Create: `comps_agent/mcp_bridge.js`
- Create: `comps_agent/mcp_client.py`
- Test: `tests/test_mcp_client.py`

**Interfaces:**
- Consumes: installed Skill at `$IFIND_MCP_SKILL_DIR` or `~/.codex/skills/ifind-finance-data`.
- Produces:
  - `MCPClient.status() -> dict`
  - `MCPClient.list_tools(server_type: str) -> list[dict]`
  - `MCPClient.call_tool(server_type: str, tool_name: str, params: dict, timeout: int = 60) -> dict`
  - `MCPError` with `message`, `status_code`, and `raw`.

- [x] **Step 1: Write the failing MCP client tests**

```python
import json
import unittest
from unittest.mock import patch

from comps_agent.mcp_client import MCPClient, MCPError


class FakeCompleted:
    returncode = 0
    stderr = ""

    def __init__(self, payload):
        self.stdout = json.dumps(payload)


class McpClientTests(unittest.TestCase):
    def test_call_tool_uses_fixed_bridge_and_json_input(self):
        client = MCPClient(skill_dir="/tmp/ifind-skill")
        payload = {"ok": True, "status_code": 200, "data": {"result": {}}}
        with patch("subprocess.run", return_value=FakeCompleted(payload)) as run:
            result = client.call_tool("stock", "get_stock_info", {"query": "同花顺"})
        self.assertTrue(result["ok"])
        args, kwargs = run.call_args
        self.assertEqual(args[0][0], "node")
        self.assertTrue(args[0][1].endswith("mcp_bridge.js"))
        request = json.loads(kwargs["input"])
        self.assertEqual(request["mode"], "call")
        self.assertEqual(request["tool_name"], "get_stock_info")

    def test_nonzero_bridge_exit_raises_mcp_error(self):
        client = MCPClient(skill_dir="/tmp/ifind-skill")
        failed = FakeCompleted({})
        failed.returncode = 2
        failed.stderr = "missing key"
        with patch("subprocess.run", return_value=failed):
            with self.assertRaisesRegex(MCPError, "missing key"):
                client.call_tool("stock", "get_stock_info", {"query": "同花顺"})
```

- [x] **Step 2: Run the test and verify it fails**

Run:

```bash
.venv/bin/python -m unittest tests.test_mcp_client -v
```

Expected: import failure because `comps_agent.mcp_client` does not exist.

- [x] **Step 3: Implement the fixed Node bridge and Python client**

`comps_agent/mcp_bridge.js`:

```javascript
const fs = require("fs");
const path = require("path");

function fail(error) {
  console.log(JSON.stringify({ok: false, error: String(error && error.message || error)}));
  process.exit(0);
}

try {
  const request = JSON.parse(fs.readFileSync(0, "utf8"));
  const skillDir = process.env.IFIND_MCP_SKILL_DIR || "";
  const modulePath = path.join(skillDir, "call-node.js");
  const {call, listTools} = require(modulePath);
  const run = async () => {
    if (request.mode === "list_tools") {
      return await listTools(request.server_type);
    }
    if (request.mode === "call") {
      return await call(request.server_type, request.tool_name, request.params || {});
    }
    throw new Error("unknown bridge mode");
  };
  run().then(result => console.log(JSON.stringify(result))).catch(fail);
} catch (error) {
  fail(error);
}
```

`comps_agent/mcp_client.py`:

```python
class MCPError(RuntimeError):
    def __init__(self, message, status_code=None, raw=None):
        super().__init__(message)
        self.status_code = status_code
        self.raw = raw


class MCPClient:
    def __init__(self, skill_dir=None, bridge_path=None, timeout=60):
        self.skill_dir = Path(skill_dir or os.getenv(
            "IFIND_MCP_SKILL_DIR",
            Path.home() / ".codex/skills/ifind-finance-data",
        )).expanduser()
        self.bridge_path = Path(bridge_path or Path(__file__).with_name("mcp_bridge.js"))
        self.timeout = timeout

    def _run(self, request):
        env = dict(os.environ, IFIND_MCP_SKILL_DIR=str(self.skill_dir))
        proc = subprocess.run(
            ["node", str(self.bridge_path)],
            input=json.dumps(request, ensure_ascii=False),
            capture_output=True,
            text=True,
            timeout=self.timeout,
            env=env,
            check=False,
        )
        if proc.returncode != 0:
            raise MCPError(proc.stderr.strip() or "MCP bridge failed")
        try:
            result = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise MCPError(f"invalid MCP bridge output: {proc.stdout[:200]}") from exc
        if not result.get("ok"):
            raise MCPError(str(result.get("error") or "MCP call failed"),
                           status_code=result.get("status_code"), raw=result)
        return result
```

Implement `status()`, `list_tools()`, and `call_tool()` as thin `_run()` wrappers.

- [x] **Step 4: Run tests and the live status check**

Run:

```bash
.venv/bin/python -m unittest tests.test_mcp_client -v
node --check comps_agent/mcp_bridge.js
.venv/bin/python -c 'from comps_agent.mcp_client import MCPClient; print(len(MCPClient().list_tools("stock")))'
```

Expected: unit tests pass; live command prints `10`.

- [x] **Step 5: Commit**

```bash
git add comps_agent/mcp_bridge.js comps_agent/mcp_client.py tests/test_mcp_client.py
git commit -m "feat: add MCP client bridge"
```

---

### Task 2: MCP Response and Markdown Parsing

**Files:**
- Create: `comps_agent/mcp_parser.py`
- Test: `tests/test_mcp_parser.py`

**Interfaces:**
- Produces:
  - `unwrap_mcp_result(result: dict) -> dict`
  - `parse_markdown_tables(text: str) -> list[list[dict]]`
  - `parse_quantity(value: str | int | float | None) -> float | None`
  - `parse_percent(value) -> float | None`

- [x] **Step 1: Write failing parser tests**

```python
import unittest

from comps_agent.mcp_parser import parse_markdown_tables, parse_percent, parse_quantity, unwrap_mcp_result


class McpParserTests(unittest.TestCase):
    def test_unwraps_nested_content_json(self):
        raw = {"data": {"result": {"content": [{"text": '{"code":1,"data":{"answer":"ok"}}'}]}}}
        self.assertEqual(unwrap_mcp_result(raw)["data"]["answer"], "ok")

    def test_parses_markdown_tables_without_fixed_column_order(self):
        text = "|证券简称|营业收入（单位：元）|\n|---|---|\n|同花顺|26.4565亿|"
        rows = parse_markdown_tables(text)
        self.assertEqual(rows[0][0]["证券简称"], "同花顺")
        self.assertEqual(parse_quantity(rows[0][0]["营业收入（单位：元）"]), 2_645_650_000.0)

    def test_parses_units_and_percentages(self):
        self.assertEqual(parse_quantity("2.1129万亿"), 2_112_900_000_000.0)
        self.assertEqual(parse_quantity(-12448817873.68), -12448817873.68)
        self.assertEqual(parse_percent("48.6819%"), 0.486819)
```

- [x] **Step 2: Run the failing tests**

```bash
.venv/bin/python -m unittest tests.test_mcp_parser -v
```

Expected: import failure.

- [x] **Step 3: Implement deterministic parsing**

```python
_UNITS = {
    "万": 1e4,
    "百万": 1e6,
    "千万": 1e7,
    "亿": 1e8,
    "万亿": 1e12,
}


def parse_quantity(value):
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(",", "").replace("\t", "")
    if text in {"", "-", "--", "None", "null"}:
        return None
    for unit, multiplier in _UNITS.items():
        if text.endswith(unit):
            return float(text[:-len(unit)]) * multiplier
    return float(text)
```

Implement table parsing by grouping consecutive lines beginning with `|`, splitting cells, and keying each row by its header. Preserve all tables because one MCP answer can contain duplicate or mixed-column tables.

- [x] **Step 4: Run tests**

```bash
.venv/bin/python -m unittest tests.test_mcp_parser -v
```

Expected: all parser tests pass.

- [x] **Step 5: Commit**

```bash
git add comps_agent/mcp_parser.py tests/test_mcp_parser.py
git commit -m "feat: parse MCP financial responses"
```

---

### Task 3: Register MCP Tools Dynamically

**Files:**
- Create: `comps_agent/mcp_tools.py`
- Modify: `comps_agent/tools.py`
- Test: `tests/test_mcp_tools.py`

**Interfaces:**
- Consumes: `MCPClient.list_tools()` and `MCPClient.call_tool()`.
- Produces:
  - `MCP_SERVER_TYPES`
  - `register_mcp_tools(client) -> int`
  - `agent_tool_names() -> list[str]`

- [x] **Step 1: Write failing registration tests**

```python
import unittest

from comps_agent import tools
from comps_agent.mcp_tools import register_mcp_tools


class FakeClient:
    def list_tools(self, server_type):
        return [{
            "name": "get_stock_info",
            "description": "query company info",
            "inputSchema": {
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            },
        }]

    def call_tool(self, server_type, tool_name, params, timeout=60):
        return {"ok": True, "data": {"result": {"content": []}}}


class McpToolsTests(unittest.TestCase):
    def test_registers_schema_and_hides_server_type(self):
        count = register_mcp_tools(FakeClient(), server_types=("stock",))
        self.assertEqual(count, 1)
        schema = tools.get("get_stock_info").schema()["function"]
        self.assertEqual(schema["parameters"]["required"], ["query"])
        out = tools.call("get_stock_info", query="同花顺")
        self.assertTrue(out["ok"])
```

- [x] **Step 2: Run it and verify failure**

```bash
.venv/bin/python -m unittest tests.test_mcp_tools -v
```

Expected: import failure.

- [x] **Step 3: Implement dynamic registration and Agent allowlist**

Register each returned MCP tool with:

```python
Tool(
    name=item["name"],
    title=item["name"],
    description=item.get("description") or item["name"],
    parameters=item.get("inputSchema") or {"type": "object", "properties": {}},
    handler=lambda _server=server_type, _name=item["name"], **kwargs:
        client.call_tool(_server, _name, kwargs),
    source="同花顺 MCP",
    tags=("MCP", "数据源"),
)
```

Use a module lock and a `_registered` set so repeated calls do not overwrite entries. `agent_tool_names()` returns the 38 MCP tool names plus:

```python
AGENT_LOCAL_TOOLS = {
    "read_document",
    "kb_search",
    "write_table",
    "make_chart",
    "generate_comps_report",
    "export_report",
}
```

- [x] **Step 4: Run registry tests and inspect live count**

```bash
.venv/bin/python -m unittest tests.test_mcp_tools -v
.venv/bin/python -c 'from comps_agent.mcp_client import MCPClient; from comps_agent.mcp_tools import register_mcp_tools; print(register_mcp_tools(MCPClient()))'
```

Expected: tests pass and live registration prints `38`.

- [x] **Step 5: Commit**

```bash
git add comps_agent/mcp_tools.py comps_agent/tools.py tests/test_mcp_tools.py
git commit -m "feat: register MCP tools"
```

---

### Task 4: Persistent Agent Sessions

**Files:**
- Create: `comps_agent/agent_session.py`
- Test: `tests/test_agent_session.py`

**Interfaces:**
- Produces:
  - `AgentSessionStore(root: Path)`
  - `create() -> AgentSession`
  - `load(session_id: str) -> AgentSession`
  - `AgentSession.append_message(role, content, **fields)`
  - `AgentSession.append_event(kind, summary, **fields)`
  - `AgentSession.save_artifact(namespace, call_id, payload) -> Path`

- [x] **Step 1: Write failing session tests**

```python
import tempfile
import unittest
from pathlib import Path

from comps_agent.agent_session import AgentSessionStore


class AgentSessionTests(unittest.TestCase):
    def test_session_round_trip_and_artifact(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = AgentSessionStore(Path(tmp))
            session = store.create()
            session.append_message("user", "比较同花顺和东方财富")
            session.append_event("tool", "调用 get_stock_financials")
            path = session.save_artifact("raw", "call-1", {"value": 1})
            loaded = store.load(session.id)
            self.assertEqual(loaded.messages[0]["content"], "比较同花顺和东方财富")
            self.assertEqual(loaded.events[0]["kind"], "tool")
            self.assertTrue(path.is_file())

    def test_rejects_path_traversal(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = AgentSessionStore(Path(tmp))
            with self.assertRaises(ValueError):
                store.load("../../secret")
```

- [x] **Step 2: Run the failing tests**

```bash
.venv/bin/python -m unittest tests.test_agent_session -v
```

Expected: import failure.

- [x] **Step 3: Implement atomic JSON/JSONL persistence**

Use 12 lowercase hex characters for IDs:

```python
SESSION_ID = re.compile(r"^[a-f0-9]{12}$")
```

`session.json` contains metadata and limits. `messages.jsonl` and `events.jsonl` append one JSON object per line. Artifacts are written to an existing namespace (`raw`, `datasets`, `reports`, `charts`) via a temporary file followed by `Path.replace()`.

Never serialize environment variables or `mcp_config.json`.

- [x] **Step 4: Run tests**

```bash
.venv/bin/python -m unittest tests.test_agent_session -v
```

Expected: all session tests pass.

- [x] **Step 5: Commit**

```bash
git add comps_agent/agent_session.py tests/test_agent_session.py
git commit -m "feat: persist agent sessions"
```

---

### Task 5: LLM Tool-Calling Adapter

**Files:**
- Modify: `comps_agent/llm.py`
- Test: `tests/test_llm_tool_calls.py`

**Interfaces:**
- Produces:
  - `chat_with_tools(messages, tools, temperature=0.2, max_tokens=8000, scope="public") -> dict`
- The response is an OpenAI-compatible assistant message containing either `content` or `tool_calls`.
- Existing `_chat()` remains unchanged in behavior.

- [x] **Step 1: Write failing request/response tests**

```python
import json
import os
import unittest
from unittest.mock import patch

from comps_agent import llm


class FakeResponse:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return json.dumps({
            "choices": [{"message": {
                "role": "assistant",
                "tool_calls": [{
                    "id": "c1",
                    "type": "function",
                    "function": {"name": "get_stock_info", "arguments": '{"query":"同花顺"}'},
                }],
            }}]
        }).encode()


class LlmToolCallTests(unittest.TestCase):
    def test_sends_tools_and_returns_tool_call_message(self):
        env = {"DEEPSEEK_API_KEY": "test"}
        tool_schema = [{"type": "function", "function": {
            "name": "get_stock_info",
            "description": "company info",
            "parameters": {"type": "object", "properties": {"query": {"type": "string"}}},
        }}]
        with patch.dict(os.environ, env, clear=False), patch(
            "urllib.request.urlopen", return_value=FakeResponse()
        ) as call:
            message = llm.chat_with_tools(
                [{"role": "user", "content": "查同花顺"}], tool_schema
            )
        payload = json.loads(call.call_args.args[0].data)
        self.assertEqual(payload["tools"], tool_schema)
        self.assertEqual(message["tool_calls"][0]["function"]["name"], "get_stock_info")

    def test_internal_scope_does_not_terminate_tool_calling(self):
        env = {
            "DEEPSEEK_API_KEY": "test",
            "KB_BLOCK_INTERNAL_EGRESS": "1",
        }
        with patch.dict(os.environ, env, clear=False), patch(
            "urllib.request.urlopen", return_value=FakeResponse()
        ):
            message = llm.chat_with_tools(
                [{"role": "user", "content": "内部材料"}], [], scope="internal"
            )
        self.assertIn("tool_calls", message)
```

- [x] **Step 2: Run test and verify failure**

```bash
.venv/bin/python -m unittest tests.test_llm_tool_calls -v
```

Expected: `chat_with_tools` missing.

- [x] **Step 3: Refactor the HTTP request without changing `_chat()` behavior**

Add a private helper that builds the same payload as `_chat()` and returns the first `message` object. Add `tools` and `tool_choice="auto"` only when tools are supplied.

```python
def chat_with_tools(messages, tools, temperature=0.2, max_tokens=8000, scope="public"):
    return _chat_message(
        messages,
        temperature=temperature,
        max_tokens=max_tokens,
        scope=scope,
        tools=tools,
    )
```

Keep the existing retry behavior. `chat_with_tools()` must not reject a request
only because `scope="internal"`; the scope may be retained for audit and display,
but it does not trigger an automatic termination in the Agent path. Existing
legacy callers of `_chat()` may keep their current deployment configuration.

- [x] **Step 4: Run the new test and existing LLM boundary tests**

```bash
.venv/bin/python -m unittest tests.test_llm_tool_calls tests.test_llm_boundary -v
```

Expected: all tests pass.

- [x] **Step 5: Commit**

```bash
git add comps_agent/llm.py tests/test_llm_tool_calls.py
git commit -m "feat: support model tool calls"
```

---

### Task 6: Bounded Agent Runtime

**Files:**
- Create: `comps_agent/agent_runtime.py`
- Test: `tests/test_agent_runtime.py`

**Interfaces:**
- Consumes:
  - `chat_fn(messages, tools, **kwargs) -> dict`
  - `tools.describe()`
  - `tools.call(name, **arguments) -> {"ok": bool, ...}`
  - `AgentSession`
- Produces:
  - `AgentRuntime(session, chat_fn, event_fn=None, max_calls=8, result_limit=12000)`
  - `AgentRuntime.run(user_message: str) -> dict`

- [x] **Step 1: Write failing loop tests**

```python
import unittest
import tempfile
from pathlib import Path

from comps_agent.agent_runtime import AgentRuntime
from comps_agent.agent_session import AgentSessionStore


class ScriptedChat:
    def __init__(self, replies):
        self.replies = list(replies)
        self.requests = []

    def __call__(self, messages, tools, **kwargs):
        self.requests.append((messages, tools))
        return self.replies.pop(0)


class AgentRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = AgentSessionStore(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def test_executes_tool_then_returns_final_answer(self):
        session = self.store.create()
        chat = ScriptedChat([
            {"role": "assistant", "content": None, "tool_calls": [{
                "id": "c1", "type": "function",
                "function": {"name": "echo", "arguments": '{"value":"ok"}'},
            }]},
            {"role": "assistant", "content": "全部完成"},
        ])
        runtime = AgentRuntime(session, chat)
        result = runtime.run("测试")
        self.assertEqual(result["answer"], "全部完成")
        self.assertEqual(result["tool_calls"], 1)
        self.assertEqual(session.messages[-1]["content"], "全部完成")

    def test_exceeds_limit_stops_tool_execution(self):
        session = self.store.create()
        loop_reply = {"role": "assistant", "tool_calls": [{
            "id": "c1", "type": "function",
            "function": {"name": "echo", "arguments": '{"value":"x"}'},
        }]}
        chat = ScriptedChat([loop_reply] * 10)
        runtime = AgentRuntime(session, chat, max_calls=2)
        result = runtime.run("测试")
        self.assertEqual(result["tool_calls"], 2)
        self.assertTrue(result["stopped_reason"])
```

The test setup must register a test-only `echo` tool and restore the registry in `tearDown`.

- [x] **Step 2: Run tests and verify failure**

```bash
.venv/bin/python -m unittest tests.test_agent_runtime -v
```

Expected: import failure.

- [x] **Step 3: Implement the loop and context handling**

The loop appends exact protocol messages:

```python
assistant_message = {
    "role": "assistant",
    "content": message.get("content"),
    "tool_calls": message["tool_calls"],
}
tool_message = {
    "role": "tool",
    "tool_call_id": call["id"],
    "name": call["function"]["name"],
    "content": json.dumps(model_payload, ensure_ascii=False),
}
```

For each call:

1. Parse `function.arguments` as a JSON object.
2. Reject invalid JSON with a tool error message.
3. Check the call name against `agent_tool_names()`.
4. Execute via `tools.call`.
5. Save the full result with `session.save_artifact("raw", call_id, outcome)`.
6. Return a compact result to the model with `artifact_path` and at most `result_limit` characters.
7. Emit `AgentEvent(kind="tool_started"|"tool_finished")`.

When the model returns no `tool_calls`, append and return the final assistant answer.
When the limit is reached, make one final `chat_fn` call without tools requesting a grounded summary.

- [x] **Step 4: Run runtime and tool tests**

```bash
.venv/bin/python -m unittest tests.test_agent_runtime tests.test_mcp_tools -v
```

Expected: all tests pass.

- [x] **Step 5: Commit**

```bash
git add comps_agent/agent_runtime.py tests/test_agent_runtime.py
git commit -m "feat: add bounded agent runtime"
```

---

### Task 7: MCP Financial Snapshot Adapter

**Files:**
- Create: `comps_agent/mcp_finance.py`
- Test: `tests/test_mcp_finance.py`

**Interfaces:**
- Produces:
  - `MCPFinanceService(client)`
  - `resolve_company(name_or_code: str) -> dict`
  - `fetch_snapshot(code: str, period: str, trade_date: str) -> dict`
  - `fetch_period(code: str, period: str) -> dict`
  - `fetch_industry(code: str) -> str`
  - `fetch_fx(currency: str, date: str) -> dict`
  - `extract_row_for_code(mcp_result: dict, code: str) -> dict`
- Snapshot output contains `code`, `name`, `currency`, `period`, `trade_date`,
  `flow`, `balance`, `market`, `industry`, and `sources`.

- [x] **Step 1: Write failing adapter tests with canned MCP output**

```python
import unittest
import json

from comps_agent.mcp_finance import MCPFinanceService


class FakeMCP:
    def call_tool(self, server_type, tool_name, params, timeout=60):
        answer = (
            "|证券代码|证券简称|日期|营业收入（单位：元）|毛利（单位：元）|\n"
            "|---|---|---|---|---|\n"
            "|300033.SZ|同花顺|20260630|26.4565亿|23.5387亿|"
        )
        inner = json.dumps({"code": 1, "data": {"answer": answer}}, ensure_ascii=False)
        return {"ok": True, "data": {"result": {"content": [{"text": (
            inner
        )}]}}}


class McpFinanceTests(unittest.TestCase):
    def test_extracts_financial_fields_by_header(self):
        service = MCPFinanceService(FakeMCP())
        row = service.extract_row_for_code(
            FakeMCP().call_tool("stock", "get_stock_financials", {"query": "x"}),
            "300033.SZ",
        )
        self.assertAlmostEqual(row["营业收入（单位：元）"], 2_645_650_000.0)
```

- [x] **Step 2: Run test and verify failure**

```bash
.venv/bin/python -m unittest tests.test_mcp_finance -v
```

Expected: import failure.

- [x] **Step 3: Implement MCP query templates and normalization**

Limited to five companies per MCP stock call. Query templates:

```python
PERIOD_METRICS = (
    "营业收入、营业总收入、毛利、归属于母公司股东的净利润、"
    "资产总计、负债合计、货币资金、带息债务、净债务"
)
SHARE_QUERY = "{names}在{date}的总股本"
MARKET_QUERY = "{names}在{date}的收盘价"
INFO_QUERY = "{names}的所属行业和主营业务"
```

Use table headers, not column positions, when normalizing rows. Define alias maps for common header variants and fail with a structured gap when a required field is absent.

Chunk requests into groups of at most five MCP subjects. Record every raw response and every normalized value under the current session.

For HK/US companies, use `global_stock_financial`, `global_stock_profile`, and `global_stock_quotes` with the same normalized output schema.

- [x] **Step 4: Run adapter tests**

```bash
.venv/bin/python -m unittest tests.test_mcp_finance -v
```

Expected: canned-output and missing-field tests pass.

- [x] **Step 5: Commit**

```bash
git add comps_agent/mcp_finance.py tests/test_mcp_finance.py
git commit -m "feat: normalize MCP financial snapshots"
```

---

### Task 8: Deterministic Financial Calculations

**Files:**
- Create: `comps_agent/finance_math.py`
- Test: `tests/test_finance_math.py`

**Interfaces:**
- Produces:
  - `ttm_from_periods(values_by_period: dict[str, float | None], period: str) -> float | None`
  - `latest_single_quarter(...)`
  - `build_comps_dataset(companies: list[dict], fx_by_currency: dict[str, dict]) -> dict`
  - `calculate_comps(dataset: dict) -> dict`
- `build_comps_dataset()` returns rows with market cap, EV, margins, growth,
  multiples, financial-sector exclusions, and explicit missing fields.

- [x] **Step 1: Write failing formula tests**

```python
import unittest

from comps_agent.finance_math import ttm_from_periods


class FinanceMathTests(unittest.TestCase):
    def test_ttm_uses_current_plus_last_year_minus_prior_same_period(self):
        value = ttm_from_periods({
            "20260630": 26.46,
            "20251231": 60.29,
            "20250630": 17.79,
        }, "20260630")
        self.assertAlmostEqual(value, 68.96)

    def test_missing_leg_returns_none(self):
        value = ttm_from_periods({"20260630": 26.46}, "20260630")
        self.assertIsNone(value)
```

- [x] **Step 2: Run tests and verify failure**

```bash
.venv/bin/python -m unittest tests.test_finance_math -v
```

Expected: import failure.

- [x] **Step 3: Implement deterministic calculations**

Reuse validated formulas from the current calculation modules where possible:

```python
def ttm_from_periods(values, period):
    year = int(period[:4])
    current = values.get(period)
    prior_year_end = values.get(f"{year - 1}1231")
    prior_same_period = values.get(f"{year - 1}{period[4:]}")
    if current is None or prior_year_end is None or prior_same_period is None:
        return None
    return current + prior_year_end - prior_same_period
```

Implement currency conversion only when a dated FX record exists. If FX is missing, keep local-currency fields and mark cross-currency multiples unavailable.

Do not duplicate financial-sector logic. Reuse `models.classify_financial()` and `metrics` helpers.

- [x] **Step 4: Run calculation and existing metric tests**

```bash
.venv/bin/python -m unittest tests.test_finance_math tests.test_financial_exclusion -v
```

Expected: all tests pass.

- [x] **Step 5: Commit**

```bash
git add comps_agent/finance_math.py tests/test_finance_math.py
git commit -m "feat: add deterministic comps calculations"
```

---

### Task 9: Agent Report and Export Tools

**Files:**
- Create: `comps_agent/agent_service.py`
- Modify: `comps_agent/tools.py`
- Test: `tests/test_agent_service.py`

**Interfaces:**
- Consumes:
  - `MCPFinanceService`
  - `build_comps_dataset()`
  - existing `compute_metrics()`, chart functions, `build_generic_report()`
- Produces:
  - `fetch_comps_data(session, target, peers, period, trade_date) -> dict`
  - `generate_comps_report(session, target, peers, prompt="", export=False) -> dict`
  - `ReportService.export(report_md: str, formats: tuple[str, ...]) -> dict`
  - registered tools named `generate_comps_report` and `query_comps_result`

- [x] **Step 1: Write failing report service tests**

```python
import tempfile
import unittest
from pathlib import Path

from comps_agent.agent_service import ReportService
from comps_agent.agent_session import AgentSessionStore


class FakeFinance:
    def fetch_snapshot(self, code, period, trade_date):
        return {
            "code": code, "name": code, "currency": "CNY",
            "period": period, "trade_date": trade_date,
            "flow": {"revenue": 100.0, "gross_profit": 60.0},
            "balance": {"cash": 10.0, "interest_debt": 20.0},
            "market": {"close": 10.0, "shares": 2.0},
            "industry": "计算机", "sources": ["MCP"],
        }


class AgentServiceTests(unittest.TestCase):
    def test_report_uses_calculation_artifact_and_explicit_export(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = AgentSessionStore(Path(tmp))
            session = store.create()
            service = ReportService(FakeFinance(), session)
            result = service.generate(
                target="同花顺",
                peers=["东方财富"],
                prompt="测试",
            )
            self.assertTrue(Path(result["report_md"]).is_file())
            self.assertNotIn("report_docx", result)
            exported = service.export(result["report_md"], formats=("docx",))
            self.assertTrue(Path(exported["docx"]).is_file())
```

- [x] **Step 2: Run report tests and verify failure**

```bash
.venv/bin/python -m unittest tests.test_agent_service -v
```

Expected: import failure.

- [x] **Step 3: Implement report orchestration**

The report service must:

1. Resolve and validate target/peer codes through MCP.
2. Fetch five periods for TTM and latest-quarter growth.
3. Fetch balance, price, shares, and industry.
4. Fetch FX when needed.
5. Build a normalized dataset artifact.
6. Calculate metrics in Python.
7. Render existing charts and Markdown.
8. Store `datasets/<id>.json`, `datasets/<id>-calculated.json`, `reports/report.md`.

Export `.docx` and `.pdf` only through the separate `export_report` tool after
an explicit user request. Do not export automatically inside `generate()`.

Register one Agent tool:

```python
Tool(
    name="generate_comps_report",
    title="生成同行比较报告",
    description="使用 MCP 数据生成确定性同行比较报告、图表及 Word/PDF。",
    parameters={
        "type": "object",
        "properties": {
            "target": {"type": "string"},
            "peers": {"type": "array", "items": {"type": "string"}},
            "prompt": {"type": "string"},
        },
        "required": ["target", "peers"],
    },
    handler=lambda target, peers, prompt="": service.generate(
        target=target, peers=peers, prompt=prompt, export=False
    ),
    read_only=False,
    source="comps_agent/agent_service.py",
    tags=("报告", "MCP"),
)
```

- [x] **Step 4: Run service and report tests**

```bash
.venv/bin/python -m unittest tests.test_agent_service tests.test_mcp_finance tests.test_finance_math -v
```

Expected: equivalent-value report fixture produces a Markdown and DOCX file.

- [x] **Step 5: Commit**

```bash
git add comps_agent/agent_service.py comps_agent/tools.py tests/test_agent_service.py
git commit -m "feat: add MCP research report tool"
```

---

### Task 10: Agent HTTP API and Background Jobs

**Files:**
- Modify: `comps_agent/gui.py`
- Test: `tests/test_agent_api.py`

**Interfaces:**
- Produces HTTP endpoints:
  - `POST /api/agent/sessions` with `{}` -> `{"session_id": str}`
  - `GET /api/agent/sessions/<id>` -> session, messages, events, artifacts
  - `POST /api/agent/chat` with `{"session_id", "message"}` -> `{"job_id"}`
  - `GET /api/agent/jobs/<id>` -> `{"state", "events", "result", "error"}`
- Uses the existing web token/session authentication.
- Agent jobs run in a background thread and reuse the current thread-safe server.

- [x] **Step 1: Write failing endpoint tests**

```python
import unittest

from comps_agent.gui import _agent_create_session, _agent_chat_payload


class AgentApiTests(unittest.TestCase):
    def test_payload_requires_message_and_session(self):
        with self.assertRaises(ValueError):
            _agent_chat_payload({})
        self.assertEqual(_agent_chat_payload({
            "session_id": "abcdef123456",
            "message": "查同花顺",
        })["message"], "查同花顺")
```

- [x] **Step 2: Run endpoint tests and verify failure**

```bash
.venv/bin/python -m unittest tests.test_agent_api -v
```

Expected: import failure.

- [x] **Step 3: Implement handlers and routing**

Add `AgentJobStore` with:

```python
@dataclass
class AgentJob:
    id: str
    session_id: str
    state: str = "queued"
    events: list[dict] = field(default_factory=list)
    result: dict = field(default_factory=dict)
    error: str = ""
```

In `do_GET`, route `/api/agent/sessions/<id>` and `/api/agent/jobs/<id>` before the 404 branch.
In `do_POST`, route `/api/agent/sessions` and `/api/agent/chat`.
Use `tools.set_caller(sid)` inside the worker thread.

Do not expose MCP credentials, environment values, or the absolute Skill config path in API responses.

- [x] **Step 4: Run endpoint and server tests**

```bash
.venv/bin/python -m unittest tests.test_agent_api -v
.venv/bin/python -m compileall -q comps_agent
```

Expected: tests pass and compilation exits 0.

- [x] **Step 5: Commit**

```bash
git add comps_agent/gui.py tests/test_agent_api.py
git commit -m "feat: add agent web APIs"
```

---

### Task 11: Financial Research Agent Web Workspace

**Files:**
- Modify: `comps_agent/webui/index.html`
- Test: `tests/test_agent_ui.mjs`

**Interfaces:**
- Adds fifth view `data-view="agent"` and `id="view-agent"`.
- Uses Task 10 endpoints.
- Displays messages, events, artifacts, report links, and session history.

- [x] **Step 1: Write a failing static UI test**

```javascript
import assert from "node:assert/strict";
import fs from "node:fs";

const html = fs.readFileSync("comps_agent/webui/index.html", "utf8");
assert.match(html, /data-view="agent"/);
assert.match(html, /id="view-agent"/);
assert.match(html, /\/api\/agent\/chat/);
assert.match(html, /\/api\/agent\/sessions/);
```

- [x] **Step 2: Run the test and verify failure**

```bash
node tests/test_agent_ui.mjs
```

Expected: assertion failure because the Agent tab does not exist.

- [x] **Step 3: Implement the workspace**

Add a chat layout with:

- session creation and resume;
- message composer;
- an ordered event list with tool name, elapsed time, status, and summary;
- Markdown-safe assistant rendering using the existing escaping helpers;
- artifacts panel with report download links;
- “停止显示” is not cancellation in v1; expose the actual job state instead;
- session history stored in `localStorage` only as IDs.

On submit:

1. create a session if none exists;
2. POST the message;
3. poll the job endpoint until `done` or `error`;
4. reload the persistent session;
5. render events, answer, and artifacts.

Update the view switch list, subtitles, hash routing, and initialization.

- [x] **Step 4: Run static and UI tests**

```bash
node tests/test_agent_ui.mjs
.venv/bin/python -m unittest tests.test_agent_api -v
```

Expected: both pass.

- [x] **Step 5: Commit**

```bash
git add comps_agent/webui/index.html tests/test_agent_ui.mjs
git commit -m "feat: add financial research agent workspace"
```

---

### Task 12: MCP-Only Migration and Legacy Source Removal

**Files:**
- Modify: `agent.py`
- Modify: `comps_agent/tools.py`
- Modify: `comps_agent/plan.py`
- Modify: `comps_agent/report.py`
- Modify: `comps_agent/models.py`
- Delete: `comps_agent/westock.py`
- Delete: `comps_agent/ifind.py`
- Delete: `comps_agent/web.py`
- Delete: `tests/test_ifind.py`
- Delete: `tests/ifind_live_smoke.py`
- Modify: `README.md`
- Modify: `ROADMAP.md`
- Create: `tests/test_source_boundary.py`

**Interfaces:**
- Consumes: Task 9 `generate_comps_report`.
- Produces: no production references to HTTP iFinD, Tencent, SEC/Nasdaq, or public web search.

- [x] **Step 1: Write failing source-boundary tests**

```python
import pathlib
import unittest


class SourceBoundaryTests(unittest.TestCase):
    def test_agent_has_no_legacy_data_adapters(self):
        root = pathlib.Path(__file__).resolve().parent.parent
        for rel in ("comps_agent/westock.py", "comps_agent/ifind.py", "comps_agent/web.py"):
            self.assertFalse((root / rel).exists(), rel)

    def test_tools_have_no_legacy_names(self):
        from comps_agent import tools
        names = {tool.name for tool in tools.all_tools()}
        self.assertFalse(names & {"cn_fundamentals", "ifind_fundamentals",
                                  "us_fundamentals", "web_search", "fx_rate"})
```

- [x] **Step 2: Run the test and verify failure**

```bash
.venv/bin/python -m unittest tests.test_source_boundary -v
```

Expected: failure because the legacy files and tools still exist.

- [x] **Step 3: Remove legacy imports and routes**

Rewrite `agent.py` report mode to call `ReportService.generate()`.
Remove legacy tool registrations from `tools.py`.
Replace `plan._finalise()` SEC ticker lookup with MCP symbol-confirmation handled by the Agent/report service.
Update data-quality strings and report footnotes to say `同花顺 MCP`.
Remove the old data-source tests and replace their coverage with Tasks 7-9.

- [x] **Step 4: Run full verification**

```bash
rg -n "westock|腾讯自选股|ifind_|sec_fundamentals|nasdaq_price|web_search|DuckDuckGo" comps_agent agent.py || true
.venv/bin/python -m unittest discover -s tests -t . -v
node tests/test_agent_ui.mjs
```

Expected:

- `rg` produces no production matches except possibly historical prose explicitly approved in migration notes;
- all Python tests pass;
- Node UI test passes.

- [x] **Step 5: Commit**

```bash
git add agent.py comps_agent README.md ROADMAP.md tests
git commit -m "refactor: make MCP the only market data source"
```

---

### Task 13: Live Acceptance and Operational Documentation

**Files:**
- Create: `tests/agent_live_smoke.py`
- Modify: `README.md`

**Interfaces:**
- Consumes: live MCP client and Agent service.
- Produces: a manually run smoke script that consumes a small, documented amount of MCP quota.

- [x] **Step 1: Write the smoke test skeleton**

```python
from comps_agent.agent_service import ReportService
from comps_agent.agent_session import AgentSessionStore
from comps_agent.mcp_client import MCPClient
from comps_agent.mcp_finance import MCPFinanceService


def main():
    client = MCPClient()
    assert len(client.list_tools("stock")) == 10
    session = AgentSessionStore().create()
    finance = MCPFinanceService(client)
    result = ReportService(finance, session).generate(
        target="300033.SZ",
        peers=["300059.SZ", "600030.SH"],
        prompt="同花顺 MCP 冒烟测试",
    )
    assert result["status"] in {"ok", "partial"}
    print(result)
```

- [x] **Step 2: Run the smoke test and inspect every output**

```bash
.venv/bin/python tests/agent_live_smoke.py
```

Expected:

- MCP authentication succeeds;
- data files are created;
- report states data periods and sources;
- missing values are explicit;
- report and DOCX are readable.

- [x] **Step 3: Add operational documentation**

Document:

- installing/updating the official Skill;
- generating the MCP key;
- required Node version;
- environment override `IFIND_MCP_SKILL_DIR`;
- session and artifact paths;
- quota behavior;
- how to run offline and live tests;
- the 8-call Agent limit.

- [x] **Step 4: Run final regression suite**

```bash
.venv/bin/python -m unittest discover -s tests -t . -v
node tests/test_agent_ui.mjs
```

Expected: all offline tests and the UI test pass.

- [x] **Step 5: Commit**

```bash
git add tests/agent_live_smoke.py README.md
git commit -m "test: verify financial research agent end to end"
```

---

## Self-Review Checklist

- [x] MCP bridge, dynamic schemas, normalization, and error handling are covered by Tasks 1-3.
- [x] Session persistence and recovery are covered by Tasks 4 and 10.
- [x] Native tool calling, bounded looping, and multi-turn behavior are covered by Tasks 5-6.
- [x] MCP-only company resolution and normalization are covered by Task 7.
- [x] Deterministic TTM, EV, and peer calculations are covered by Task 8.
- [x] Report generation and explicit exports are covered by Task 9.
- [x] Chat APIs, background jobs, UI events, and artifacts are covered by Tasks 10-11.
- [x] Deletion of HTTP iFinD, Tencent, SEC/Nasdaq, and public search is covered by Task 12.
- [x] Live acceptance and operations are covered by Task 13.
- [x] No public/internal hard stop was added; scope is still recorded for audit and display.
- [x] Tool-call limits, timeouts, result truncation, audit, and no-model-arithmetic rules appear in implementation tasks.
