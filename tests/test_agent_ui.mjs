import assert from "node:assert/strict";
import fs from "node:fs";

const html = fs.readFileSync("comps_agent/webui/index.html", "utf8");
assert.match(html, /data-view="agent"/);
assert.match(html, /id="view-agent"/);
assert.match(html, /id="agent-chat"/);
assert.match(html, /id="agent-message"/);
assert.match(html, /id="agent-send"/);
assert.match(html, /\/api\/agent\/chat/);
assert.match(html, /\/api\/agent\/sessions/);
assert.match(html, /function agentInit/);
assert.match(html, /function agentSend/);
assert.match(html, /content_html/);
assert.match(html, /\.agent-msg table/);
assert.match(html, /agent-report-preview/);
assert.match(html, /报告预览/);
assert.match(html, /\.agent-msg img/);
