import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import test from "node:test";
import vm from "node:vm";
import { fileURLToPath } from "node:url";

const repo = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const html = readFileSync(resolve(repo, "comps_agent/webui/index.html"), "utf8");
const inlineScript = [...html.matchAll(/<script(?:\s[^>]*)?>([\s\S]*?)<\/script>/g)]
  .map(match => match[1])
  .join("\n");

function extractFunction(name) {
  const start = inlineScript.search(new RegExp(`function\\s+${name}\\s*\\(`));
  assert.notEqual(start, -1, `缺少函数 ${name}`);

  const bodyStart = inlineScript.indexOf("{", start);
  let depth = 0;
  for (let index = bodyStart; index < inlineScript.length; index += 1) {
    if (inlineScript[index] === "{") depth += 1;
    if (inlineScript[index] === "}") depth -= 1;
    if (depth === 0) return inlineScript.slice(start, index + 1);
  }
  throw new Error(`函数 ${name} 没有闭合`);
}

function loadUiFunctions(names, globals = {}) {
  const source = names.map(extractFunction).join("\n")
    + `\n({${names.join(", ")}});`;
  return vm.runInNewContext(source, { ...globals });
}

test("inline browser script parses as one program", () => {
  assert.doesNotThrow(() => new vm.Script(inlineScript, { filename: "index-inline.js" }));
});

test("question settings are fixed without exposing generation or retrieval controls", () => {
  assert.doesNotMatch(html, /\bid=["']kb-use-llm["']/);
  assert.doesNotMatch(html, /\bid=["']kb-ask-mode["']/);
});

test("module navigation lives in a collapsible left rail", () => {
  assert.match(html, /<aside class="app-nav" id="app-nav"/);
  assert.match(html, /id="app-nav-toggle"/);
  assert.match(html, /id="app-nav-scrim"/);
  assert.match(html, /\.app-nav\.collapsed/);
  assert.match(html, /function appNavSet/);
  assert.match(html, /comps_nav_open/);
});

test("retrieval count controls are removed from the composer", () => {
  assert.doesNotMatch(html, />条数</);
  assert.match(html, /id="kb-ask-topk" value="8"/);
});

test("plain Enter sends the question and prevents a newline", () => {
  let asks = 0;
  const api = loadUiFunctions(["kbQuestionKeydown"], { kbAsk: () => { asks += 1; } });
  const event = {
    key: "Enter",
    shiftKey: false,
    isComposing: false,
    prevented: false,
    preventDefault() { this.prevented = true; },
  };

  api.kbQuestionKeydown(event);

  assert.equal(event.prevented, true);
  assert.equal(asks, 1);
});

test("Shift+Enter keeps the textarea newline behavior", () => {
  let asks = 0;
  const api = loadUiFunctions(["kbQuestionKeydown"], { kbAsk: () => { asks += 1; } });
  const event = {
    key: "Enter",
    shiftKey: true,
    isComposing: false,
    prevented: false,
    preventDefault() { this.prevented = true; },
  };

  api.kbQuestionKeydown(event);

  assert.equal(event.prevented, false);
  assert.equal(asks, 0);
});

test("Enter during IME composition does not send a partial Chinese question", () => {
  let asks = 0;
  const api = loadUiFunctions(["kbQuestionKeydown"], { kbAsk: () => { asks += 1; } });
  const event = {
    key: "Enter",
    shiftKey: false,
    isComposing: true,
    prevented: false,
    preventDefault() { this.prevented = true; },
  };

  api.kbQuestionKeydown(event);

  assert.equal(event.prevented, false);
  assert.equal(asks, 0);
});

test("question payload always enables model conclusions and hybrid retrieval", () => {
  const api = loadUiFunctions(["kbAskPayload"]);
  const payload = JSON.parse(JSON.stringify(api.kbAskPayload("去年营收", "投后项目", "8")));

  assert.deepEqual(payload, {
    question: "去年营收",
    use_llm: true,
    scope: "投后项目",
    retrieval: "hybrid",
    top_k: 8,
  });
});

test("citation sources start collapsed", () => {
  const api = loadUiFunctions(["kbCitationsHtml", "escapeHtml"]);
  const rendered = api.kbCitationsHtml([
    { index: 1, source: "报表.xlsx", section: "资产负债表", text: "货币资金", used: true },
  ]);

  assert.match(rendered, /^<details class="srcs"><summary>/);
  assert.doesNotMatch(rendered, /<details class="srcs" open>/);
  assert.match(rendered, /<summary>引文来源 · 点开查看原文<\/summary>/);
  assert.doesNotMatch(rendered, /引文来源（\d+）/);
  assert.doesNotMatch(rendered, /条被回答引用/);
});

test("answer metadata does not advertise retrieval hit counts", () => {
  const api = loadUiFunctions(["kbAnswerMeta", "escapeHtml"]);
  const rendered = api.kbAnswerMeta({
    retrieval: "hybrid", scope: "aa", projects: 1, hits: 169,
    answer_source: "llm", vector: { coverage: 1 },
    llm: { model: "Qwen3.8-Flash-Next-bQzB", used: true },
  });

  assert.doesNotMatch(rendered, /命中\s*169/);
  assert.match(rendered, /知识库：aa/);
});

test("citation jump opens the source section and matched citation", () => {
  const api = loadUiFunctions(["bindCitationJumps"]);
  const sources = { open: false };
  const row = {
    open: false,
    closest(selector) { return selector === ".srcs" ? sources : null; },
    scrollIntoView() {},
  };
  const cite = {
    dataset: {},
    textContent: "[2]",
    onclick: null,
  };
  const root = {
    querySelectorAll(selector) { return selector === ".cite" ? [cite] : []; },
    querySelector(selector) {
      return selector === '.src[data-idx="2"]' ? row : null;
    },
  };

  api.bindCitationJumps(root);
  cite.onclick();

  assert.equal(sources.open, true);
  assert.equal(row.open, true);
});

test("comparison renders a table, citation links, and an inline chart", () => {
  const api = loadUiFunctions([
    "kbComparisonHtml", "kbComparisonGroupHtml", "kbComparisonRowsHtml",
    "kbCitationLinks", "escapeHtml",
  ]);
  const rendered = api.kbComparisonHtml({
    available: true,
    periods: ["2024-12-31", "2025-06-30"],
    groups: [{
      report_type: "资产负债表",
      basis: "期末余额",
      comparable: true,
      note: "",
      rows: [{
        metric: "货币资金",
        prior_display: "24,777,285.55",
        current_display: "115,698,755.64",
        delta_display: "+90,921,470.09",
        pct_display: "+366.95%",
        sources: [1, 2],
      }],
    }],
    charts: [{ title: "资产负债表关键指标（万元）", svg: "<svg viewBox=\"0 0 10 10\"></svg>" }],
    notes: ["金额由完整报表行程序计算。"],
  });

  assert.match(rendered, /数据对比/);
  assert.match(rendered, /<table>/);
  assert.match(rendered, /货币资金/);
  assert.match(rendered, /\+366\.95%/);
  assert.match(rendered, /data-cite-n="1"/);
  assert.match(rendered, /<svg viewBox="0 0 10 10"><\/svg>/);
});

test("comparison renders every period and adjacent-period changes", () => {
  const api = loadUiFunctions([
    "kbComparisonHtml", "kbComparisonGroupHtml", "kbComparisonRowsHtml",
    "kbCitationLinks", "escapeHtml",
  ]);
  const rendered = api.kbComparisonHtml({
    available: true,
    periods: ["2024-06-30", "2024-12-31", "2025-06-30"],
    groups: [{
      report_type: "资产负债表",
      basis: "期末余额",
      rows: [{
        metric: "货币资金",
        values: [
          { period: "2024-06-30", display: "100" },
          { period: "2024-12-31", display: "120" },
          { period: "2025-06-30", display: "150" },
        ],
        changes: [
          { from: "2024-06-30", to: "2024-12-31", delta_display: "+20.00", pct_display: "+20.00%" },
          { from: "2024-12-31", to: "2025-06-30", delta_display: "+30.00", pct_display: "+25.00%" },
        ],
        sources: [1, 2, 3],
      }],
    }],
    charts: [],
    notes: [],
  });

  assert.match(rendered, /2024-06-30 → 2024-12-31 → 2025-06-30/);
  assert.match(rendered, /<th>2024-06-30<\/th><th>2024-12-31<\/th><th>2025-06-30<\/th>/);
  assert.match(rendered, /2024-12-31 → 2025-06-30 变化额/);
  assert.match(rendered, /<td>100<\/td><td>120<\/td><td>150<\/td>/);
  assert.match(rendered, /\+30\.00/);
  assert.match(rendered, /\+25\.00%/);
});

test("comparison shows missing values without styling them as growth", () => {
  const api = loadUiFunctions([
    "kbComparisonHtml", "kbComparisonGroupHtml", "kbComparisonRowsHtml",
    "kbCitationLinks", "escapeHtml",
  ]);
  const rendered = api.kbComparisonHtml({
    available: true,
    periods: ["2024-06-30", "2024-12-31", "2025-06-30"],
    groups: [{
      report_type: "资产负债表",
      basis: "期末余额",
      rows: [{
        metric: "短期借款",
        values: [
          { period: "2024-06-30", display: "0.00", missing: false },
          { period: "2024-12-31", display: "缺失（非0）", missing: true },
          { period: "2025-06-30", display: "0.00", missing: false },
        ],
        changes: [
          {
            from: "2024-06-30", to: "2024-12-31",
            delta_display: "—（缺失，不计算）", pct_display: "—", missing: true,
          },
          {
            from: "2024-12-31", to: "2025-06-30",
            delta_display: "—（缺失，不计算）", pct_display: "—", missing: true,
          },
        ],
        sources: [1, 2, 3],
      }],
    }],
    charts: [],
    notes: [],
  });

  assert.match(rendered, /0\.00<\/td><td>缺失（非0）<\/td><td>0\.00<\/td>/);
  assert.match(rendered, /class="delta-missing"/);
  assert.doesNotMatch(rendered, /class="delta-up"/);
});

test("answer tools offer Word, Markdown, CSV and knowledge-base archive", () => {
  const api = loadUiFunctions(["kbAnswerToolsHtml", "escapeHtml"]);
  const rendered = api.kbAnswerToolsHtml({
    answer: "结论",
    scope: "aa",
    comparison: { available: true, periods: ["2024-06", "2025-06-30"] },
  });

  assert.match(rendered, /data-kb-export="docx"/);
  assert.match(rendered, /data-kb-export="md"/);
  assert.match(rendered, /data-kb-export="csv"/);
  assert.match(rendered, /data-kb-archive="1"/);
  assert.match(rendered, /存入知识库/);
});

test("answer tools omit CSV when the answer has no comparison table", () => {
  const api = loadUiFunctions(["kbAnswerToolsHtml", "escapeHtml"]);
  const rendered = api.kbAnswerToolsHtml({ answer: "结论", scope: "aa" });

  assert.match(rendered, /data-kb-export="docx"/);
  assert.doesNotMatch(rendered, /data-kb-export="csv"/);
});

test("export filename prefers the UTF-8 header sent by the server", () => {
  const api = loadUiFunctions(["kbExportFilename"]);
  const response = {
    headers: {
      get(name) {
        return name === "Content-Disposition"
          ? "attachment; filename=\"report.docx\"; filename*=UTF-8''%E4%B8%89%E6%9C%9F%E5%AF%B9%E6%AF%94.docx"
          : null;
      },
    },
  };

  assert.equal(api.kbExportFilename(response, "docx"), "三期对比.docx");
});

test("full comparison stays collapsed and includes non-key metrics", () => {
  const api = loadUiFunctions([
    "kbComparisonHtml", "kbComparisonGroupHtml", "kbComparisonRowsHtml",
    "kbCitationLinks", "escapeHtml",
  ]);
  const keyRow = {
    metric: "货币资金", prior_display: "100", current_display: "1000",
    delta_display: "+900", pct_display: "+900%", sources: [1], key: true,
  };
  const extraRow = {
    metric: "应收票据", prior_display: "20", current_display: "50",
    delta_display: "+30", pct_display: "+150%", sources: [2], key: false,
  };
  const rendered = api.kbComparisonHtml({
    available: true,
    periods: ["2024-12-31", "2025-06-30"],
    groups: [{report_type: "资产负债表", basis: "期末余额", rows: [keyRow]}],
    all_groups: [{report_type: "资产负债表", basis: "期末余额", rows: [keyRow, extraRow]}],
    counts: {key: 1, all: 2},
    charts: [],
    notes: [],
  });

  assert.match(rendered, /<details class="kb-compare-all"><summary>展开全部可比科目（2 项/);
  assert.doesNotMatch(rendered, /<details class="kb-compare-all" open>/);
  assert.match(rendered, /应收票据/);
});

test("all metrics still render when no default key metric matches", () => {
  const api = loadUiFunctions([
    "kbComparisonHtml", "kbComparisonGroupHtml", "kbComparisonRowsHtml",
    "kbCitationLinks", "escapeHtml",
  ]);
  const rendered = api.kbComparisonHtml({
    available: true,
    periods: ["2024-12-31", "2025-06-30"],
    groups: [],
    all_groups: [{
      report_type: "其他表", basis: "期末余额",
      rows: [{
        metric: "专项科目", prior_display: "1", current_display: "2",
        delta_display: "+1", pct_display: "+100%", sources: [], key: false,
      }],
    }],
    counts: {key: 0, all: 1},
    charts: [], notes: [],
  });

  assert.match(rendered, /展开全部可比科目（1 项/);
  assert.match(rendered, /专项科目/);
});

test("report structure preview is wired to the local table endpoints", () => {
  assert.match(html, /id="kb-open-tables"/);
  assert.match(html, /id="kb-table-modal"[^>]*hidden/);
  assert.match(html, /id="kb-table-scope"/);
  assert.match(html, /id="kb-table-preview"/);
  assert.match(html, /id="kb-table-more"/);
  assert.match(html, /\/api\/kb\/tables/);
  assert.match(html, /\/api\/kb\/table\?/);
  assert.match(html, /function kbTablePreviewHtml/);
  assert.match(html, /function kbTableApplyFilters/);
  assert.match(html, /function kbTableLoadMore/);
});

test("report structure list shows periods, statements and row counts", () => {
  const api = loadUiFunctions(
    ["kbTableListHtml", "kbTableProjectValue", "escapeHtml"]);
  const rendered = api.kbTableListHtml([{
    id: 16,
    project: "aa",
    project_key: "aa",
    period: "2024-06-30",
    report_type: "资产负债表",
    document_title: "aa有限公司财务报表202406",
    sheet_name: "资产负债表-合并",
    row_count: 33,
    column_count: 8,
  }], { project: "aa", id: 16 });

  assert.match(rendered, /2024-06-30 · 资产负债表/);
  assert.match(rendered, /aa有限公司财务报表202406/);
  assert.match(rendered, /33 行 × 8 列/);
  assert.match(rendered, /class="active"/);
});

test("report structure preview keeps every row and readable panel headers", () => {
  const api = loadUiFunctions(["kbTablePreviewHtml", "escapeHtml"]);
  const rendered = api.kbTablePreviewHtml({
    columns: [
      { name: "项目", display_name: "项目（第1栏）" },
      { name: "期末余额", display_name: "期末余额（第1栏）" },
      { name: "项目_2", display_name: "项目（第2栏）" },
      { name: "期末余额_2", display_name: "期末余额（第2栏）" },
    ],
    rows: [
      {
        row_number: 6,
        values: {
          项目: "货币资金", 期末余额: "24,461,079.20",
          项目_2: "短期借款", 期末余额_2: "0.00",
        },
      },
      {
        row_number: 7,
        values: {
          项目: "应收账款", 期末余额: "8,100,000.00",
          项目_2: "应付账款", 期末余额_2: "1,200,000.00",
        },
      },
    ],
  });

  assert.match(rendered, /项目（第1栏）/);
  assert.match(rendered, /项目（第2栏）/);
  assert.match(rendered, /货币资金/);
  assert.match(rendered, /短期借款/);
  assert.match(rendered, /24,461,079\.20/);
  assert.match(rendered, /<td>7<\/td>/);
});

test("SSE frames keep the event name and JSON payload", () => {
  const api = loadUiFunctions(["kbParseSseBlock"]);
  const parsed = api.kbParseSseBlock(
    'event: delta\ndata: {"text":"## 结论\\n货币资金增加 [1]。"}'
  );

  assert.equal(parsed.event, "delta");
  assert.equal(parsed.data.text, "## 结论\n货币资金增加 [1]。");
});

test("SSE parser ignores malformed or data-less frames", () => {
  const api = loadUiFunctions(["kbParseSseBlock"]);

  assert.equal(api.kbParseSseBlock("event: delta"), null);
  assert.equal(api.kbParseSseBlock("event: delta\ndata: not-json"), null);
});

test("streaming auto-scroll only follows while the reader is near the bottom", () => {
  const api = loadUiFunctions(["kbIsNearBottom"]);

  assert.equal(api.kbIsNearBottom({scrollHeight: 1000, clientHeight: 400, scrollTop: 600}), true);
  assert.equal(api.kbIsNearBottom({scrollHeight: 1000, clientHeight: 400, scrollTop: 500}), false);
  assert.equal(api.kbIsNearBottom({scrollHeight: 300, clientHeight: 400, scrollTop: 0}), true);
});

test("upward wheel and paging keys pause streaming follow", () => {
  const api = loadUiFunctions(["kbWheelBreaksFollow", "kbKeyBreaksFollow"]);

  assert.equal(api.kbWheelBreaksFollow({deltaY: -1}), true);
  assert.equal(api.kbWheelBreaksFollow({deltaY: 1}), false);
  assert.equal(api.kbKeyBreaksFollow("PageUp"), true);
  assert.equal(api.kbKeyBreaksFollow("ArrowUp"), true);
  assert.equal(api.kbKeyBreaksFollow("Home"), true);
  assert.equal(api.kbKeyBreaksFollow("ArrowDown"), false);
});

test("final rendering restores the reader position after upward scrolling", () => {
  const api = loadUiFunctions(["kbFollowScrollTop"]);
  const chat = {scrollHeight: 1000, clientHeight: 400};

  assert.equal(api.kbFollowScrollTop(chat, true, 120), 600);
  assert.equal(api.kbFollowScrollTop(chat, false, 120), 120);
});

test("knowledge-base chat disables browser scroll anchoring during streaming", () => {
  assert.match(html, /\.kb-qa \.chat\{[^}]*overflow-anchor:none/);
});
