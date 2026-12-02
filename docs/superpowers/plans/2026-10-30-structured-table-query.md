# Structured Table Query System Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace header-by-header and phrasing-by-phrasing patches with a schema-aware Excel/CSV index and deterministic structured query pipeline while preserving BM25/vector RAG fallback.

**Architecture:** Extract Excel/CSV rows into typed table records in each category's SQLite database, resolve user questions into a validated query-plan object, compile that plan into parameterized SQL, and return deterministic rows/counts. If no valid structured plan exists, retain the current hybrid retrieval path.

**Tech Stack:** Python 3.12, standard-library SQLite, existing `documents.py` text extraction, BM25/FTS5, internal Qwen3-Embedding gateway vectors, unittest.

**Spec:** `docs/superpowers/specs/2026-10-30-structured-table-query-design.md`

## Global Constraints

- Structured indexing in this phase covers `.xlsx`, `.xlsm`, `.xltx`, `.csv`, and `.tsv` only.
- Word/PPT tables remain in the existing text RAG path.
- Never execute SQL generated directly by a language model.
- Query values must be SQL parameters; identifiers must come from the table-column catalog.
- Structured counts are complete and must not be truncated by `top_k`.
- Normal list output is capped at 100 rows; the true matched count must still be returned.
- Structured results keep `answer_source="exact"` and add `query_mode="structured"`.
- Preserve existing BM25/vector behavior when structured planning is unavailable.
- Global search must deduplicate the same logical record across categories.
- Spreadsheet records take precedence over Word/PPT embedded-table records.
- Existing user edits in the worktree must not be overwritten or included in task commits unless directly required.

---

### Task 1: Structured Table Model and Excel/CSV Extraction

**Files:**
- Create: `comps_agent/table_index.py`
- Create: `tests/test_table_index.py`

**Interfaces:**
- Consumes: existing Excel display-format behavior in `comps_agent/kb.py`.
- Produces:
  - `NormalizedValue(raw: str, display: str, text_norm: str, number: float | None, date: str | None, data_type: str)`
  - `TableColumn(ordinal: int, name: str, normalized_name: str, data_type: str, number_format: str, aliases: list[str])`
  - `TableRecord(row_number: int, raw: dict[str, object], display: dict[str, str], values: dict[str, NormalizedValue], record_hash: str)`
  - `StructuredTable(table_key: str, title: str, sheet_name: str, header_row: int, columns: list[TableColumn], records: list[TableRecord], fingerprint: str)`
  - `extract_tables(path: Path, data: bytes | None = None) -> list[StructuredTable]`

- [ ] **Step 1: Write failing extraction tests**

```python
from pathlib import Path
import tempfile
import unittest
from comps_agent.table_index import extract_tables
from tests.test_kb_xlsx import _xlsx_fixture


class TestStructuredTableExtraction(unittest.TestCase):
    def test_extracts_headers_types_display_and_row_numbers(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "projects.xlsx"
            path.write_bytes(_xlsx_fixture())
            tables = extract_tables(path)
        self.assertEqual(len(tables), 1)
        table = tables[0]
        self.assertEqual(table.sheet_name, "sheet1")
        row = next(item for item in table.records
                   if item.display.get("项目名称") == "26")
        self.assertEqual(row.row_number, 28)
        self.assertEqual(row.display["投资时间"], "2022-05-26")
        self.assertEqual(row.display["目前余额"], "19,904.90")
        self.assertEqual(row.display["IRR"], "13.11%")
        self.assertAlmostEqual(row.values["IRR"].number, 0.131149342660799)
```

- [ ] **Step 2: Run test and verify RED**

Run:

```bash
.venv/bin/python -m unittest tests.test_table_index.TestStructuredTableExtraction.test_extracts_headers_types_display_and_row_numbers -v
```

Expected: FAIL because `comps_agent.table_index` does not exist.

- [ ] **Step 3: Implement the model and extraction API**

Use the current xlsx header detection, coordinate parsing, and Excel display formatting from `comps_agent/kb.py` as the reference implementation. The new module owns parsing so `kb.py` can import it later.

```python
@dataclass(frozen=True)
class NormalizedValue:
    raw: str
    display: str
    text_norm: str
    number: float | None
    date: str | None
    data_type: str


@dataclass(frozen=True)
class TableColumn:
    ordinal: int
    name: str
    normalized_name: str
    data_type: str
    number_format: str = ""
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True)
class TableRecord:
    row_number: int
    raw: dict[str, object]
    display: dict[str, str]
    values: dict[str, NormalizedValue]
    record_hash: str


@dataclass(frozen=True)
class StructuredTable:
    table_key: str
    title: str
    sheet_name: str
    header_row: int
    columns: tuple[TableColumn, ...]
    records: tuple[TableRecord, ...]
    fingerprint: str


def extract_tables(path: Path, data: bytes | None = None) -> list[StructuredTable]:
    raw = data if data is not None else path.read_bytes()
    ext = path.suffix.lower()
    if ext in {".xlsx", ".xlsm", ".xltx"}:
        matrices = _xlsx_matrices(raw)
    elif ext in {".csv", ".tsv"}:
        matrices = _csv_matrices(path, raw)
    else:
        return []
    return [_structured_table(path, name, matrix) for name, matrix in matrices]
```

`_structured_table` must:

1. Normalize header text.
2. Infer each column type from non-empty samples: `date`, `percent`, `number`, `boolean`, or `text`.
3. Build raw/display/query values for every row.
4. Preserve Excel/CSV row numbers.
5. Generate a stable record hash from normalized row key + raw values.
6. Generate a stable table fingerprint from sheet name, headers, and normalized records.

- [ ] **Step 4: Run extraction and existing Excel tests**

Run:

```bash
.venv/bin/python -m unittest tests.test_table_index tests.test_kb_xlsx -v
```

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add comps_agent/table_index.py tests/test_table_index.py
git commit -m "feat: add structured spreadsheet extraction"
```

---

### Task 2: SQLite Structured Tables and Transactional Replacement

**Files:**
- Modify: `comps_agent/kb.py:504`
- Create: `tests/test_table_storage.py`

**Interfaces:**
- Consumes: `table_index.extract_tables()`, `StructuredTable`, `TableRecord`.
- Produces:
  - `store_structured_tables(con: sqlite3.Connection, doc_id: int, path: Path, data: bytes) -> dict`
  - `delete_structured_doc(con: sqlite3.Connection, doc_id: int) -> None`
  - SQLite tables from the design spec.

- [ ] **Step 1: Write failing storage tests**

```python
class TestStructuredStorage(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="table-storage-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.path = self.tmp / "projects.xlsx"
        self.path.write_bytes(_xlsx_fixture())
        self.con = kb._connect(self.tmp / "kb")
        self.doc_id = self.con.execute(
            "INSERT INTO documents(path,title,kind,size,mtime,hash,owner,note,"
            "indexed_at,parser) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (str(self.path), self.path.stem, "xlsx", self.path.stat().st_size,
             self.path.stat().st_mtime, "test-hash", "", "", "now", "test"),
        ).lastrowid

    def tearDown(self):
        self.con.close()

    def test_replace_is_idempotent_and_indexes_values(self):
        first = kb.store_structured_tables(
            self.con, self.doc_id, self.path, self.path.read_bytes())
        second = kb.store_structured_tables(
            self.con, self.doc_id, self.path, self.path.read_bytes())
        self.assertEqual(first["tables"], 1)
        self.assertEqual(first["records"], 40)
        self.assertEqual(second["records"], 40)
        row = self.con.execute(
            "SELECT tv.text_norm FROM table_values tv "
            "JOIN table_columns tc ON tc.id=tv.column_id "
            "WHERE tc.normalized_name='项目名称' AND tv.text_norm='26'"
        ).fetchone()
        self.assertEqual(row[0], "26")
```

- [ ] **Step 2: Run test and verify RED**

Run:

```bash
.venv/bin/python -m unittest tests.test_table_storage -v
```

Expected: FAIL because structured tables/functions do not exist.

- [ ] **Step 3: Add schema and replacement functions**

Add the four tables and indexes from the design spec to `SCHEMA`. Implement:

```python
def delete_structured_doc(con, doc_id):
    record_ids = [row[0] for row in con.execute(
        "SELECT tr.id FROM table_records tr "
        "JOIN table_sources ts ON ts.id=tr.source_id WHERE ts.doc_id=?",
        (doc_id,),
    )]
    con.executemany("DELETE FROM table_values WHERE record_id=?", [(rid,) for rid in record_ids])
    con.execute("DELETE FROM table_records WHERE source_id IN "
                "(SELECT id FROM table_sources WHERE doc_id=?)", (doc_id,))
    con.execute("DELETE FROM table_columns WHERE source_id IN "
                "(SELECT id FROM table_sources WHERE doc_id=?)", (doc_id,))
    con.execute("DELETE FROM table_sources WHERE doc_id=?", (doc_id,))


def store_structured_tables(con, doc_id, path, data):
    delete_structured_doc(con, doc_id)
    tables = table_index.extract_tables(path, data)
    for table in tables:
        source_id = con.execute(
            "INSERT INTO table_sources(doc_id,table_key,title,sheet_name,"
            "header_row,record_count,fingerprint,created_at) VALUES(?,?,?,?,?,?,?,?)",
            (doc_id, table.table_key, table.title, table.sheet_name, table.header_row,
             len(table.records), table.fingerprint,
             time.strftime("%Y-%m-%d %H:%M:%S")),
        ).lastrowid
        for column in table.columns:
            con.execute(
                "INSERT INTO table_columns(source_id,ordinal,name,normalized_name,"
                "data_type,number_format,aliases_json) VALUES(?,?,?,?,?,?,?)",
                (source_id, column.ordinal, column.name, column.normalized_name,
                 column.data_type, column.number_format, json.dumps(column.aliases)),
            )
    return {"tables": len(tables), "records": sum(len(t.records) for t in tables)}
```

Complete record and `table_values` insertion in the same transaction. On any exception, roll back the current file's structured replacement before propagating.

- [ ] **Step 4: Run storage and migration tests**

Run:

```bash
.venv/bin/python -m unittest tests.test_table_storage tests.test_kb_quality -v
```

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add comps_agent/kb.py tests/test_table_storage.py
git commit -m "feat: persist structured spreadsheet records"
```

---

### Task 3: Field Catalog and Alias Resolution

**Files:**
- Create: `comps_agent/table_query.py`
- Create: `tests/test_table_query.py`

**Interfaces:**
- Consumes: `table_columns` rows from SQLite.
- Produces:
  - `ColumnRef(source_id: int, column_id: int, name: str, normalized_name: str, data_type: str)`
  - `resolve_column(con: sqlite3.Connection, name: str, source_ids: list[int]) -> list[ColumnRef]`
  - `available_fields(con: sqlite3.Connection, source_ids: list[int]) -> list[str]`

- [ ] **Step 1: Write failing alias tests**

```python
class TestFieldResolution(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="table-query-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.path = self.tmp / "projects.xlsx"
        self.path.write_bytes(_xlsx_fixture())
        self.con = kb._connect(self.tmp / "kb")
        doc_id = self.con.execute(
            "INSERT INTO documents(path,title,kind,size,mtime,hash,owner,note,"
            "indexed_at,parser) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (str(self.path), self.path.stem, "xlsx", self.path.stat().st_size,
             self.path.stat().st_mtime, "test-hash", "", "", "now", "test"),
        ).lastrowid
        kb.store_structured_tables(
            self.con, doc_id, self.path, self.path.read_bytes())
        self.source_id = self.con.execute(
            "SELECT id FROM table_sources LIMIT 1").fetchone()[0]

    def tearDown(self):
        self.con.close()

    def test_resolves_generic_field_aliases(self):
        refs = resolve_column(self.con, "投资额", [self.source_id])
        self.assertTrue(refs)
        self.assertEqual(refs[0].name, "投资金额（万元）")
        self.assertTrue(resolve_column(self.con, "内部收益率", [self.source_id]))
        self.assertFalse(resolve_column(self.con, "不存在的字段", [self.source_id]))
```

- [ ] **Step 2: Run test and verify RED**

Run:

```bash
.venv/bin/python -m unittest tests.test_table_query.TestFieldResolution -v
```

Expected: FAIL because `table_query.py` does not exist.

- [ ] **Step 3: Implement resolution order**

Implement exact name, normalized name, built-in aliases, and FTS candidate lookup in that order. Define the alias map from the design spec:

```python
FIELD_ALIASES = {
    "名称": "项目名称",
    "项目名": "项目名称",
    "企业名称": "项目名称",
    "公司名称": "项目名称",
    "投资日期": "投资时间",
    "投资年份": "投资时间",
    "金额": "投资金额（万元）",
    "投资额": "投资金额（万元）",
    "出资金额": "投资金额（万元）",
    "内部收益率": "IRR",
    "所属行业": "行业",
}
```

No raw SQL identifier may come from the user. Return empty results for unknown fields.

- [ ] **Step 4: Run tests**

```bash
.venv/bin/python -m unittest tests.test_table_query.TestFieldResolution -v
```

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add comps_agent/table_query.py tests/test_table_query.py
git commit -m "feat: resolve structured table fields and aliases"
```

---

### Task 4: Deterministic Query Planning

**Files:**
- Modify: `comps_agent/table_query.py`
- Modify: `tests/test_table_query.py`

**Interfaces:**
- Consumes: `resolve_column()` and available table values.
- Produces:
  - `QueryFilter(column: str, op: str, value: object)`
  - `QueryPlan(intent: str, source_ids: tuple[int, ...], filters: tuple[QueryFilter, ...], select: tuple[str, ...], sort: tuple[tuple[str, str], ...], limit: int)`
  - `plan_query(con: sqlite3.Connection, question: str, source_ids: list[int]) -> QueryPlan | None`

- [ ] **Step 1: Write failing plan tests**

```python
def test_plans_year_list_with_requested_columns(self):
    plan = plan_query(
        self.con,
        "请从投资时间里找到2026年投资的项目，并列示出名称和金额",
        [self.source_id],
    )
    self.assertIsNotNone(plan)
    self.assertEqual(plan.intent, "list")
    self.assertEqual(plan.filters[0].column, "投资时间")
    self.assertEqual(plan.filters[0].op, "year")
    self.assertEqual(plan.filters[0].value, "2026")
    self.assertIn("项目名称", plan.select)
    self.assertIn("投资金额（万元）", plan.select)


def test_plans_industry_count(self):
    plan = plan_query(self.con, "半导体材料项目有几个", [self.source_id])
    self.assertEqual(plan.intent, "count")
    self.assertEqual(plan.filters[0], QueryFilter("行业", "eq", "半导体材料"))
```

- [ ] **Step 2: Run test and verify RED**

```bash
.venv/bin/python -m unittest tests.test_table_query.TestPlanning -v
```

Expected: FAIL because `plan_query` is missing.

- [ ] **Step 3: Implement rule planning**

Implement generic operators and column-driven value matching:

- Detect count/list/sum/min/max/avg intent.
- Detect `eq`, `ne`, `contains`, comparison, range, null, and year filters.
- Resolve field names and known value examples from the catalog.
- Detect requested projection columns from field names and aliases.
- Sort by the primary filter field unless the user requests another order.
- Return `None` when any required field is unresolved.

```python
def plan_query(con, question, source_ids):
    fields = available_fields(con, source_ids)
    filters = _extract_filters(con, question, source_ids, fields)
    if filters is None:
        return None
    intent = _extract_intent(question)
    select = _extract_projection(question, source_ids)
    return QueryPlan(
        intent=intent,
        source_ids=tuple(source_ids),
        filters=tuple(filters),
        select=tuple(select or ["项目名称"]),
        sort=tuple(_extract_sort(question, source_ids)),
        limit=100,
    )
```

- [ ] **Step 4: Run plan tests**

```bash
.venv/bin/python -m unittest tests.test_table_query.TestPlanning -v
```

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add comps_agent/table_query.py tests/test_table_query.py
git commit -m "feat: plan structured table queries"
```

---

### Task 5: Parameterized Query Compiler and Executor

**Files:**
- Modify: `comps_agent/table_query.py`
- Modify: `tests/test_table_query.py`

**Interfaces:**
- Consumes: `QueryPlan`.
- Produces:
  - `StructuredResult(intent: str, count: int, rows: tuple[dict, ...], plan: QueryPlan, truncated: bool)`
  - `execute_plan(con: sqlite3.Connection, plan: QueryPlan) -> StructuredResult`
- Existing compatibility: `table_index._excel_number()` is used for display values.

- [ ] **Step 1: Write failing executor tests**

```python
def test_executes_industry_list_without_top_k_loss(self):
    plan = plan_query(
        self.con,
        "找到半导体设备项目，并列示出名称和金额",
        [self.source_id],
    )
    result = execute_plan(self.con, plan)
    self.assertEqual(result.count, 28)
    self.assertEqual(len(result.rows), 28)
    self.assertEqual(result.rows[0]["项目名称"], "1")


def test_rejects_unknown_column(self):
    plan = QueryPlan(
        intent="list",
        source_ids=(self.source_id,),
        filters=(QueryFilter("任意 SQL", "eq", "x"),),
        select=("项目名称",),
        sort=(),
        limit=100,
    )
    with self.assertRaises(ValueError):
        execute_plan(self.con, plan)
```

- [ ] **Step 2: Run test and verify RED**

```bash
.venv/bin/python -m unittest tests.test_table_query.TestExecution -v
```

Expected: FAIL because `execute_plan` is missing.

- [ ] **Step 3: Implement validated SQL**

Compile joins against `table_values` and `table_columns`, always resolving column IDs from the catalog:

```python
def execute_plan(con, plan):
    _validate_plan(con, plan)
    record_ids = _matching_record_ids(con, plan)
    count = len(record_ids)
    ordered = _sort_record_ids(con, plan, record_ids)
    page = ordered[:plan.limit]
    rows = _load_display_rows(con, plan, page)
    return StructuredResult(
        intent=plan.intent,
        count=count,
        rows=tuple(rows),
        plan=plan,
        truncated=count > len(rows),
    )
```

All values are SQL parameters. `_validate_plan` rejects unknown operators, unknown column IDs, and unsupported intent values.

- [ ] **Step 4: Run compiler and SQL injection tests**

```bash
.venv/bin/python -m unittest tests.test_table_query.TestExecution -v
```

Expected: PASS, including value strings containing quotes and SQL keywords.

- [ ] **Step 5: Commit**

```bash
git add comps_agent/table_query.py tests/test_table_query.py
git commit -m "feat: execute validated structured table queries"
```

---

### Task 6: Integrate Structured Storage into Knowledge-Base Indexing

**Files:**
- Modify: `comps_agent/kb.py`
- Modify: `tests/test_kb_xlsx.py`

**Interfaces:**
- Consumes: `store_structured_tables()` and existing file hash logic.
- Produces: index stats keys `structured_tables` and `structured_records`; parser signature `parse-v7+...`.

- [ ] **Step 1: Write failing indexing test**

```python
def test_index_writes_structured_rows_and_replaces_on_update(self):
    root = self.tmp / "kb-structured-index"
    project = kb.ensure_project(root, "数据总表")
    before = kb.index([str(self.path)], kb_dir=project, vectors=False)
    self.assertEqual(before["structured_tables"], 1)
    self.assertEqual(before["structured_records"], 40)
    second = kb.index([str(self.path)], kb_dir=project, vectors=False)
    self.assertEqual(second["structured_records"], 0)
    with sqlite3.connect(project / "index.db") as con:
        records = con.execute("SELECT COUNT(*) FROM table_records").fetchone()[0]
    self.assertEqual(records, 40)
```

- [ ] **Step 2: Run test and verify RED**

```bash
.venv/bin/python -m unittest tests.test_kb_xlsx.TestXlsxRecords.test_index_writes_structured_rows_and_replaces_on_update -v
```

Expected: FAIL because stats and storage integration are missing.

- [ ] **Step 3: Integrate storage**

After a file has changed or was newly added:

```python
structured = store_structured_tables(con, doc_id, path, data)
stats["structured_tables"] += structured["tables"]
stats["structured_records"] += structured["records"]
```

Before deleting an indexed document, call `delete_structured_doc(con, doc_id)`. Wrap chunk replacement and structured replacement in one transaction so a failure cannot leave partial data.

- [ ] **Step 4: Verify update, delete and parser migration**

```bash
.venv/bin/python -m unittest tests.test_kb_xlsx tests.test_kb_hybrid.TestIncrementalAndConsistency -v
```

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add comps_agent/kb.py tests/test_kb_xlsx.py
git commit -m "feat: index structured spreadsheet records"
```

---

### Task 7: Route Structured Queries Before RAG

**Files:**
- Modify: `comps_agent/kb.py`
- Modify: `comps_agent/kb_qa.py`
- Modify: `comps_agent/webui/index.html`
- Modify: `tests/test_kb_xlsx.py`

**Interfaces:**
- Consumes: `plan_query()` and `execute_plan()`.
- Produces:
  - `kb.structured_query(con: sqlite3.Connection, question: str) -> dict | None`
  - `kb.search_scope()` result keys `query_mode`, `structured`, and `plan_explanation`.
  - QA response remains compatible with `answer_source="exact"`.

- [ ] **Step 1: Write failing routing tests**

```python
def test_structured_route_wins_before_rag(self):
    result = kb.search_scope(
        "找到信息技术项目，并列示出名称和金额",
        kb_root=self.root,
        scope="数据总表",
    )
    self.assertEqual(result["query_mode"], "structured")
    self.assertEqual(result["aggregate"]["count"], 10)
    self.assertEqual(result["hits"][0]["kind"], "structured")


def test_free_text_question_still_uses_rag(self):
    result = kb.search_scope(
        "这个项目为什么延期退出",
        kb_root=self.root,
        scope="数据总表",
    )
    self.assertNotEqual(result["query_mode"], "structured")
    self.assertIn("hits", result)


def test_global_structured_results_deduplicate_records(self):
    duplicate = kb.ensure_project(self.root, "另一分类")
    target = duplicate / kb.MATERIALS_DIRNAME / self.path.name
    target.write_bytes(self.path.read_bytes())
    kb.index([str(target)], kb_dir=duplicate, vectors=False)
    result = kb.search_scope(
        "找到信息技术项目，并列示出名称和金额",
        kb_root=self.root,
        scope="",
    )
    self.assertEqual(result["aggregate"]["count"], 10)
```

- [ ] **Step 2: Run test and verify RED**

```bash
.venv/bin/python -m unittest tests.test_kb_xlsx.TestXlsxRecords.test_structured_route_wins_before_rag -v
```

Expected: FAIL because `query_mode="structured"` is not returned.

- [ ] **Step 3: Route and map result**

In `search_scope()`, for each selected category:

```python
structured = structured_query(con, query)
if structured is not None:
    return structured
# existing BM25/vector search follows
```

For global scope, merge structured rows using:

```python
identity = (
    row["source"],
    row["table_key"],
    row["record_hash"],
)
```

Keep the first/newest source for duplicate identities and compute
`aggregate["count"]` from the deduplicated rows.

Structured hit shape:

```python
{
    "text": "；".join(f"{name}：{value}" for name, value in row.items()),
    "section": "structured",
    "kind": "structured",
    "source": source_title,
    "path": source_path,
    "project": project_name,
    "row_number": row_number,
    "exact_match": True,
}
```

In QA, keep deterministic list/count formatting. In the UI, add:

```javascript
res.query_mode === "structured"
  ? "结构化表格查询：数据库筛选与计数"
  : existingLabel
```

- [ ] **Step 4: Run routing, QA and UI syntax tests**

```bash
.venv/bin/python -m unittest tests.test_kb_xlsx tests.test_kb_qa -v
node -e "const fs=require('fs');const h=fs.readFileSync('comps_agent/webui/index.html','utf8');[...h.matchAll(/<script(?:\\s[^>]*)?>([\\s\\S]*?)<\\/script>/gi)].forEach((m,i)=>{try{new Function(m[1])}catch(e){throw new Error('script '+i+': '+e.message)}})"
```

Expected: PASS and `checked` script output without syntax errors.

- [ ] **Step 5: Commit**

```bash
git add comps_agent/kb.py comps_agent/kb_qa.py comps_agent/webui/index.html tests/test_kb_xlsx.py
git commit -m "feat: route questions through structured table queries"
```

---

### Task 8: Optional Model Planner and Safety Boundary

**Files:**
- Modify: `comps_agent/table_query.py`
- Modify: `tests/test_table_query.py`
- Modify: `.env.example`

**Interfaces:**
- Consumes: existing `llm._chat()` and internal-scope data boundary.
- Produces:
  - `plan_query_with_llm(con, question, source_ids) -> QueryPlan | None`
  - Config toggle `KB_TABLE_LLM_PLANNER=0` by default.

- [ ] **Step 1: Write failing model-plan validation tests**

```python
def test_llm_plan_is_validated_before_execution(self):
    payload = {
        "intent": "list",
        "filters": [{"column": "行业", "op": "eq", "value": "半导体材料"}],
        "select": ["项目名称", "投资金额（万元）"],
    }
    with mock.patch.object(table_query.llm, "_chat",
                           return_value=json.dumps(payload)):
        plan = table_query.plan_query_with_llm(
            self.con, "查一下做这种材料的项目", [self.source_id])
    self.assertEqual(plan.filters[0].column, "行业")


def test_llm_sql_text_is_rejected(self):
    with mock.patch.object(table_query.llm, "_chat",
                           return_value="SELECT * FROM table_records"):
        plan = table_query.plan_query_with_llm(
            self.con, "查项目", [self.source_id])
    self.assertIsNone(plan)
```

- [ ] **Step 2: Run test and verify RED**

```bash
.venv/bin/python -m unittest tests.test_table_query.TestModelPlanning -v
```

Expected: FAIL because model planning is missing.

- [ ] **Step 3: Implement JSON-only planning**

The model prompt must contain the schema/column catalog and allowed operators, and require one JSON object. Parse using `json.loads`, validate with the same `_validate_plan()` used for execution, and return `None` on any failure.

Add:

```dotenv
# 1 = allow the model to propose a validated structured query plan.
# The model never receives raw SQL execution permission.
KB_TABLE_LLM_PLANNER=0
```

- [ ] **Step 4: Run model-planning tests**

```bash
.venv/bin/python -m unittest tests.test_table_query.TestModelPlanning -v
```

Expected: PASS; SQL strings and unknown columns are rejected.

- [ ] **Step 5: Commit**

```bash
git add comps_agent/table_query.py tests/test_table_query.py .env.example
git commit -m "feat: add validated table query planning"
```

---

### Task 9: Reindex and End-to-End Acceptance

**Files:**
- Modify: `README.md`
- Modify: `KB_DESIGN.md`
- Test: `tests/test_kb_xlsx.py`
- Test: `tests/test_kb_hybrid.py`
- Test: `tests/test_kb_qa.py`

**Interfaces:**
- Consumes: all prior tasks.
- Produces: reindexed real `数据总表`, updated operator documentation, full green suite.

- [ ] **Step 1: Add final end-to-end assertions**

```python
def test_real_world_question_contracts(self):
    cases = [
        ("2026年的投资项目有哪些", 3),
        ("找到信息技术项目，并列示出名称和金额", 10),
        ("项目名称为9的信息", 1),
    ]
    for question, expected in cases:
        with self.subTest(question=question):
            result = kb_qa.ask(question, kb_dir=self.root, scope="数据总表",
                               use_llm=False)
            self.assertEqual(result["answer_source"], "exact")
            self.assertEqual(result["aggregate"]["count"], expected)
```

- [ ] **Step 2: Run tests and verify RED where required**

```bash
.venv/bin/python -m unittest tests.test_kb_xlsx tests.test_kb_hybrid tests.test_kb_qa -v
```

Expected: any unsupported filter contract fails with a specific assertion, not a model-generated answer.

- [ ] **Step 3: Reindex the real knowledge base**

```bash
.venv/bin/python -c "from pathlib import Path; from comps_agent import kb; print(kb.index([str(Path('kb/projects/数据总表/materials'))], kb_dir=Path('kb/projects/数据总表')))"
```

Expected: `structured_tables >= 1`, `structured_records >= 75`, zero `low_quality`.

- [ ] **Step 4: Run full verification**

```bash
.venv/bin/python -m unittest discover
git diff --check
```

Expected: all tests pass, no whitespace errors.

- [ ] **Step 5: Commit documentation and final tests**

```bash
git add README.md KB_DESIGN.md tests/test_kb_xlsx.py tests/test_kb_hybrid.py tests/test_kb_qa.py
git commit -m "test: verify structured table query workflows"
```

