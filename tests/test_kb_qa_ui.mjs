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

test("question settings are fixed without exposing generation or retrieval controls", () => {
  assert.doesNotMatch(html, /\bid=["']kb-use-llm["']/);
  assert.doesNotMatch(html, /\bid=["']kb-ask-mode["']/);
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
