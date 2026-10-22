# Peer Analysis Skills Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Restore stable peer-analysis tables and report structure by exposing the old deterministic pipeline as business Skills and rendering Markdown safely in the Agent UI.

**Architecture:** MCP remains the data layer. A new peer-table layer turns calculated datasets into fixed tables, a peer-analysis service exposes granular and one-shot business Skills, and AgentRuntime treats the report Skill as a terminal action. The server adds safe Markdown HTML to chat messages so tables render instead of appearing as pipe-delimited text.

**Tech Stack:** Python 3.9 standard library, existing `unittest`, existing `mdrender`, vanilla JavaScript web UI, Node.js MCP bridge.

**Spec:** `docs/superpowers/specs/2026-10-22-peer-analysis-skills-design.md`

## Global Constraints

- MCP remains the only external financial data source.
- Financial numbers come only from deterministic Python calculations.
- A formal peer-analysis/report request must return the fixed report instead of a model-authored replacement.
- Markdown rendering must escape raw HTML and strip scripts/event attributes.
- Preserve `generate_comps_report` as a compatibility tool.
- New tools are registered through `comps_agent/tools.py` and audited.
- Agent calls remain bounded to 8 tool calls per user message.
- Use `.venv/bin/python -m unittest ... -v` for Python tests.
- Use `node tests/test_agent_ui.mjs` for frontend contract tests.

---

## File Map

### Create

- `comps_agent/peer_tables.py` - deterministic peer comparison tables.
- `comps_agent/peer_analysis.py` - business Skills over an existing `ReportService`.
- `tests/test_peer_tables.py`
- `tests/test_peer_analysis.py`

### Modify

- `comps_agent/agent_api.py` - add safe Markdown HTML to returned messages.
- `comps_agent/agent_runtime.py` - terminal report tool behavior and report prompt rules.
- `comps_agent/agent_service.py` - enrich report result and persist tables/structure.
- `comps_agent/webui/index.html` - render HTML tables and report result.
- `comps_agent/mcp_finance.py` - expose company profile/candidate fields needed by `resolve_peer_set`.
- `tests/test_agent_api.py`
- `tests/test_agent_runtime.py`
- `tests/test_agent_service.py`
- `tests/test_mcp_finance.py`
- `tests/test_agent_ui.mjs`
- `tests/agent_live_smoke.py`
- `README.md`

---

### Task 1: Safe Markdown Rendering in Agent Sessions

**Files:**
- Modify: `comps_agent/agent_api.py`
- Modify: `comps_agent/webui/index.html`
- Test: `tests/test_agent_api.py`
- Test: `tests/test_agent_ui.mjs`

**Interfaces:**
- Produces: `AgentApiService._render_message(content: str) -> str`
- `AgentApiService.get_session()` returns assistant records with `content_html`.
- UI `agentAddMessage(role, content, contentHtml="")`.

- [x] **Step 1: Write the failing API test**

```python
def test_assistant_messages_include_safe_rendered_html(self):
    session = self.service.create_session(owner="browser-a")
    session.append_message(
        "assistant",
        "|公司|营收|\n|---|---:|\n|同花顺|10|\n<script>alert(1)</script>",
    )
    loaded = self.service.get_session(session.id, owner="browser-a")
    html = loaded["messages"][0]["content_html"]
    self.assertIn("<table", html)
    self.assertIn("同花顺", html)
    self.assertNotIn("<script", html)
```

- [x] **Step 2: Run it and verify failure**

Run:

```bash
.venv/bin/python -m unittest tests.test_agent_api.AgentApiTests.test_assistant_messages_include_safe_rendered_html -v
```

Expected: missing `content_html`.

- [x] **Step 3: Implement server rendering**

In `agent_api.py`:

```python
from . import mdrender

@staticmethod
def _render_message(content: str) -> str:
    return mdrender.render(content or "")
```

In `get_session()`, copy each message and add:

```python
if item.get("role") == "assistant":
    rendered = dict(item)
    rendered["content_html"] = self._render_message(item.get("content") or "")
    out.append(rendered)
else:
    out.append(dict(item))
```

Update the UI to call:

```javascript
el.innerHTML =
  `<div class="who">${role === "user" ? "你" : "金融研究 Agent"}</div>`
  + (contentHtml || escapeHtml(content || ""));
```

Add CSS for `.agent-msg h1`, `h2`, `h3`, `table`, `th`, `td`, `ul`, and `p`.

- [x] **Step 4: Run API and UI tests**

```bash
.venv/bin/python -m unittest tests.test_agent_api -v
node tests/test_agent_ui.mjs
```

Expected: both pass.

- [x] **Step 5: Commit**

```bash
git add comps_agent/agent_api.py comps_agent/webui/index.html tests/test_agent_api.py tests/test_agent_ui.mjs
git commit -m "fix: render markdown tables in agent chat"
```

---

### Task 2: Deterministic Peer Tables

**Files:**
- Create: `comps_agent/peer_tables.py`
- Test: `tests/test_peer_tables.py`

**Interfaces:**
- Produces:
  - `build_peer_tables(calculated: dict) -> dict`
  - `build_peer_structure(calculated: dict, tables: dict) -> dict`
  - Keys: `scope_table`, `valuation_table`, `operating_table`, `data_quality_table`, `tables`, `markdown`, `missing`.

- [x] **Step 1: Write failing table tests**

```python
import unittest

from comps_agent.peer_tables import build_peer_structure, build_peer_tables


class PeerTableTests(unittest.TestCase):
    def setUp(self):
        self.calculated = {
            "metrics": {"rows": [
                {
                    "ticker": "600704.SH", "name": "物产中大",
                    "market_cap": 3.7, "ev": 7.5,
                    "ltm_revenue": 87.88, "gross_margin": 2.2,
                    "growth": -2.3, "op_margin": 1.2,
                    "ev_revenue": 0.1, "ev_gross_profit": 3.9,
                    "rule_of_40": -1.0, "pe": 7.0, "pb": 0.61,
                    "industry": "交通运输",
                }
            ]},
            "companies": [{
                "ticker": "600704.SH", "name": "物产中大",
                "industry": "交通运输", "notes": "供应链服务",
            }],
        }

    def test_builds_required_tables(self):
        out = build_peer_tables(self.calculated)
        self.assertIn("scope_table", out)
        self.assertIn("valuation_table", out)
        self.assertIn("operating_table", out)
        self.assertIn("data_quality_table", out)
        self.assertIn("物产中大", out["valuation_table"])
        self.assertIn("0.1x", out["valuation_table"])
        self.assertEqual(len(out["tables"]["valuation"]), 1)

    def test_builds_fixed_architecture_sections(self):
        tables = build_peer_tables(self.calculated)
        out = build_peer_structure(self.calculated, tables)
        self.assertIn("value_chain", out["sections"])
        self.assertIn("data_quality", out["sections"])
        self.assertIn("## 行业价值链与商业模式", out["markdown"])
```

- [x] **Step 2: Run and verify failure**

```bash
.venv/bin/python -m unittest tests.test_peer_tables -v
```

Expected: import failure.

- [x] **Step 3: Implement fixed tables**

Use helper formatters:

```python
def _x(value):
    return "n/a" if value is None else f"{value:.1f}x"

def _pct(value):
    return "n/a" if value is None else f"{value:.1f}%"

def _money(value):
    return "n/a" if value is None else f"{value:.2f}"
```

Produce markdown and a serializable `tables` object:

```python
{
    "scope": scope_rows,
    "valuation": valuation_rows,
    "operating": operating_rows,
    "data_quality": quality_rows,
}
```

`quality_rows` must list fields whose value is `None` and include `pe < 0` and `pb < 0` anomalies.

`build_peer_structure()` returns the seven sections from the spec using only
calculated fields. Its Markdown headings are:

```markdown
## 行业价值链与商业模式
## 可比组分层与纳入理由
## 估值框架与倍数解释
## 成长质量与盈利质量
## 财务结构与风险
## 数据缺口与口径警告
## 综合定位
```

- [x] **Step 4: Run table tests**

```bash
.venv/bin/python -m unittest tests.test_peer_tables -v
```

Expected: pass.

- [x] **Step 5: Commit**

```bash
git add comps_agent/peer_tables.py tests/test_peer_tables.py
git commit -m "feat: build deterministic peer tables"
```

---

### Task 3: Persist Tables and Fixed Structure in Report Service

**Files:**
- Modify: `comps_agent/agent_service.py`
- Test: `tests/test_agent_service.py`

**Interfaces:**
- Consumes: `build_peer_tables()`.
- Produces:
  - `ReportService.load_result(dataset_id) -> dict`
  - `ReportService.tables_for(dataset_id) -> dict`
  - `ReportService.structure_for(dataset_id) -> dict`
  - `ReportService.generate()` result includes `dataset_id`, `report_markdown`, `tables`, `structure`, `final_answer_mode`.

- [x] **Step 1: Write failing report result tests**

```python
def test_report_result_contains_markdown_tables_and_structure(self):
    result = self.service.generate(
        target="300033.SZ", peers=["300059.SZ"],
        period="20260630", trade_date="2026-10-21",
    )
    self.assertIn("EV / LTM Revenue", result["report_markdown"])
    self.assertIn("valuation_table", result["tables"])
    self.assertEqual(result["final_answer_mode"], "report")
    self.assertIn("架构", result["structure"]["markdown"])
```

- [x] **Step 2: Run and verify failure**

```bash
.venv/bin/python -m unittest tests.test_agent_service.AgentServiceTests.test_report_result_contains_markdown_tables_and_structure -v
```

Expected: missing result fields.

- [x] **Step 3: Implement table/structure artifacts**

After `calculate_comps()`:

```python
tables = build_peer_tables(calc_payload)
structure = build_peer_structure(calc_payload, tables)
self.session.save_artifact("datasets", dataset_id + "-tables", tables)
self.session.save_artifact("datasets", dataset_id + "-structure", structure)
```

Append the structure to the deterministic markdown and return:

```python
result.update({
    "dataset_id": dataset_id,
    "report_markdown": markdown,
    "tables": tables,
    "structure": structure,
    "final_answer_mode": "report",
})
```

`build_peer_structure()` returns:

```python
{
    "sections": {
        "value_chain": "...",
        "peer_scope": "...",
        "valuation_framework": "...",
        "growth_quality": "...",
        "financial_risk": "...",
        "data_quality": "...",
        "positioning": "...",
    },
    "markdown": "...",
}
```

Use only companies and metrics from the calculated payload.

- [x] **Step 4: Run report tests**

```bash
.venv/bin/python -m unittest tests.test_agent_service tests.test_peer_tables -v
```

Expected: pass.

- [x] **Step 5: Commit**

```bash
git add comps_agent/agent_service.py tests/test_agent_service.py
git commit -m "feat: persist peer tables and report structure"
```

---

### Task 4: Business Skill Layer and Compatibility Tools

**Files:**
- Create: `comps_agent/peer_analysis.py`
- Modify: `comps_agent/agent_service.py`
- Modify: `comps_agent/tools.py`
- Test: `tests/test_peer_analysis.py`

**Interfaces:**
- Produces:
  - `PeerAnalysisSkills(service)`
  - `resolve_peer_set(target, sector="", candidate_peers=None) -> dict`
  - `fetch_peer_dataset(target, peers, period="", trade_date="") -> dict`
  - `build_peer_tables(dataset_id) -> dict`
  - `analyze_peer_structure(dataset_id) -> dict`
  - `run_peer_analysis(target, peers=None, sector="", prompt="") -> dict`
  - `export_peer_report(dataset_id, formats=("docx",)) -> dict`

- [x] **Step 1: Write failing Skill tests**

```python
import unittest

from comps_agent.peer_analysis import PeerAnalysisSkills


class PeerSkillTests(unittest.TestCase):
    def setUp(self):
        self.skills = PeerAnalysisSkills(self.service)

    def test_resolve_peer_set_keeps_explicit_candidates(self):
        out = self.skills.resolve_peer_set(
            "300033.SZ",
            candidate_peers=["300059.SZ", "600030.SH"],
        )
        self.assertEqual(out["target"]["code"], "300033.SZ")
        self.assertEqual(len(out["peers"]), 2)

    def test_run_returns_terminal_report(self):
        out = self.skills.run_peer_analysis(
            target="300033.SZ",
            peers=["300059.SZ"],
            prompt="同行分析",
        )
        self.assertEqual(out["final_answer_mode"], "report")
        self.assertIn("| 公司 |", out["report_markdown"])
```

- [x] **Step 2: Run and verify failure**

```bash
.venv/bin/python -m unittest tests.test_peer_analysis -v
```

Expected: import failure.

- [x] **Step 3: Implement business Skills**

`resolve_peer_set` uses:

- `self.service.finance.resolve_company(target)`;
- provided candidates in order;
- `fetch_company_profile()` when no candidates are supplied;
- business/industry filters only when MCP supplies the fields.

`run_peer_analysis`:

```python
resolved = self.resolve_peer_set(target, sector, peers)
result = self.service.generate(...)
result["resolved_scope"] = resolved
return result
```

Register six tools with session-scoped handlers:

- `resolve_peer_set`
- `fetch_peer_dataset`
- `build_peer_tables`
- `analyze_peer_structure`
- `run_peer_analysis`
- `export_peer_report`

Make `generate_comps_report` call `run_peer_analysis` internally.

- [x] **Step 4: Run Skill/tool tests**

```bash
.venv/bin/python -m unittest tests.test_peer_analysis tests.test_agent_service -v
```

Expected: pass.

- [x] **Step 5: Commit**

```bash
git add comps_agent/peer_analysis.py comps_agent/agent_service.py comps_agent/tools.py tests/test_peer_analysis.py
git commit -m "feat: expose peer analysis business skills"
```

---

### Task 5: Terminal Report Behavior in Agent Runtime

**Files:**
- Modify: `comps_agent/agent_runtime.py`
- Test: `tests/test_agent_runtime.py`

**Interfaces:**
- If a tool result has `final_answer_mode == "report"`, terminal code is `report` and the following behavior applies:
  - Stop subsequent tool calls.
  - Use `report_markdown` as the final assistant answer.
  - Do not call the model again.

- [x] **Step 1: Write failing terminal-report test**

```python
def test_terminal_report_skips_second_model_summary(self):
    chat = ScriptedChat([self.tool_reply("report")])
    runtime = AgentRuntime(session, chat, allowed_tools={"report_tool"})
    result = runtime.run("生成同行报告")
    self.assertEqual(result["answer"], "# 固定报告")
    self.assertEqual(result["stopped_reason"], "report")
    self.assertEqual(len(chat.requests), 1)
```

Register `report_tool` to return:

```python
{"final_answer_mode": "report", "report_markdown": "# 固定报告"}
```

- [x] **Step 2: Run and verify failure**

```bash
.venv/bin/python -m unittest tests.test_agent_runtime.AgentRuntimeTests.test_terminal_report_skips_second_model_summary -v
```

Expected: scripted chat is called a second time and raises exhausted.

- [x] **Step 3: Implement terminal handling**

In `_execute_tool_call`, return the raw `outcome`. In the tool loop:

```python
if outcome.get("ok") and isinstance(outcome.get("result"), dict):
    report_md = outcome["result"].get("report_markdown")
    if outcome["result"].get("final_answer_mode") == "report" and report_md:
        self.session.append_message("assistant", report_md)
        self.session.update_state("idle")
        return {
            "answer": report_md,
            "tool_calls": call_count,
            "stopped_reason": "report",
            "events": list(self.session.events),
        }
```

Update the system prompt:

- “同行分析”“可比公司报告” => `run_peer_analysis`;
- do not paraphrase a terminal report;
- use `build_peer_tables` for table-only requests.

- [x] **Step 4: Run runtime tests**

```bash
.venv/bin/python -m unittest tests.test_agent_runtime -v
```

Expected: pass.

- [x] **Step 5: Commit**

```bash
git add comps_agent/agent_runtime.py tests/test_agent_runtime.py
git commit -m "feat: return terminal peer reports directly"
```

---

### Task 6: Report Preview and Artifact UX

**Files:**
- Modify: `comps_agent/webui/index.html`
- Test: `tests/test_agent_ui.mjs`

**Interfaces:**
- Chat uses `content_html`.
- Right artifact panel labels `report.md`, charts and datasets.
- `report_md` artifact gets an “扩大预览” action using the existing file URL.

- [x] **Step 1: Extend failing UI contract test**

```javascript
assert.match(html, /content_html/);
assert.match(html, /agent-report-preview/);
assert.match(html, /报告预览/);
```

- [x] **Step 2: Run and verify failure**

```bash
node tests/test_agent_ui.mjs
```

Expected: missing selectors.

- [x] **Step 3: Implement preview**

In `agentRenderSession`:

- pass `item.content_html` to `agentAddMessage`;
- detect artifact path ending `reports/report.md`;
- show `报告预览` link and file actions;
- keep Markdown download and dataset links.

Add a report preview modal or dedicated right-panel `<section id="agent-report-preview">`.

- [x] **Step 4: Run UI/API tests**

```bash
node tests/test_agent_ui.mjs
.venv/bin/python -m unittest tests.test_agent_api -v
```

Expected: pass.

- [x] **Step 5: Commit**

```bash
git add comps_agent/webui/index.html tests/test_agent_ui.mjs
git commit -m "feat: preview peer reports in agent workspace"
```

---

### Task 7: End-to-End Verification and Documentation

**Files:**
- Modify: `tests/agent_live_smoke.py`
- Modify: `README.md`

**Interfaces:**
- Live smoke checks report tables, architecture sections, table Skill and terminal report.

- [x] **Step 1: Add failing smoke assertions**

```python
assert "<table" in mdrender.render(result["report_markdown"])
assert "## 行业价值链与商业模式" in result["report_markdown"]
assert "valuation_table" in result["tables"]
assert result["final_answer_mode"] == "report"
```

- [x] **Step 2: Run offline tests before live smoke**

```bash
.venv/bin/python -m unittest discover -s tests -t . -v
node tests/test_agent_ui.mjs
```

Expected: pass.

- [x] **Step 3: Run real MCP smoke**

```bash
.venv/bin/python tests/agent_live_smoke.py
```

Expected:

- 10 stock MCP tools available;
- report generated;
- Markdown renders a table;
- valuation/operating/quality tables exist;
- architecture sections exist.

- [x] **Step 4: Update README**

Document:

- six business Skills and their order;
- `run_peer_analysis` as the formal report entry;
- table requests;
- Markdown rendering and report preview;
- compatibility behavior of `generate_comps_report`.

- [x] **Step 5: Commit**

```bash
git add README.md tests/agent_live_smoke.py
git commit -m "test: verify peer analysis skills end to end"
```

---

## Self-Review Checklist

- [ ] Table rendering root cause is fixed by Task 1.
- [ ] Deterministic tables are covered by Task 2.
- [ ] Fixed architecture structure is covered by Task 3.
- [ ] All six business Skills are covered by Task 4.
- [ ] Terminal report behavior is covered by Task 5.
- [ ] Report preview and artifact UX are covered by Task 6.
- [ ] Live acceptance and documentation are covered by Task 7.
- [ ] No plan reverses the MCP-only constraint.
- [ ] No model-computed final financial numbers are introduced.
