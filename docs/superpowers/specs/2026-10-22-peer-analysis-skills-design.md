# Peer Analysis Skills and Table Rendering Design

日期：2026-10-22

## 1. 背景

现有金融研究 Agent 已能调用 MCP 和 `generate_comps_report`，但实际使用出现两个问题：

1. Agent 最终回答中的 Markdown 表格没有渲染成 HTML 表格；
2. 同行分析和架构梳理由模型临时重写，没有稳定复用原固定报告的结构。

会话 `7d01118bea52` 的证据表明：

- `generate_comps_report` 已成功生成 `reports/report.md` 和图表；
- 最终回答中也包含多张 Markdown 表格；
- 网页使用 `escapeHtml(content)` 把整段回答当纯文本；
- 报告工具只向模型返回报告路径和指标 JSON，没有返回固定报告正文。

因此根因不是 MCP 不支持表格，而是业务 Skill 边界和前端渲染不完整。

## 2. 目标

- 把原同行比较流水线拆成可供 Agent 调用的业务 Skill；
- 正式同行分析默认使用稳定、可复现的固定报告；
- 表格和分析章节由确定性 Skill 生成，不让模型重新发明结构；
- Agent 聊天区正确渲染 Markdown 表格；
- 报告和表格可在同一会话中继续追问和导出。

## 3. 非目标

- 不恢复 HTTP iFinD、腾讯自选股、SEC/Nasdaq 或公开搜索；
- 不允许模型自行补财务数字；
- 不把所有 MCP 原子指标包装成几十个新的业务 Skill；
- 不改变自由问答的开放式 Agent 循环。

## 4. Skill 分层

MCP 原子工具继续负责取数。其上新增六个业务 Skill。

### 4.1 `resolve_peer_set`

输入目标、赛道和可选候选公司。职责：

- 使用 MCP 资料确认目标公司代码、行业和主营；
- 若请求已给候选公司，逐个校验；
- 若未给候选公司，使用 MCP 行业资料和经营相似度生成候选；
- 输出可比组、排除对象、纳入理由和待确认项。

该 Skill 不生成最终报告。

### 4.2 `fetch_peer_dataset`

输入为目标、可比组、报告期和交易日。职责：

- 从 MCP 获取五个报告期、行情、股本、资产负债表和行业资料；
- 处理最多 5 个主体的批量限制；
- 对漏字段做小查询补足；
- 生成标准化数据集和 `dataset_id`。

### 4.3 `build_peer_tables`

输入 `dataset_id`。输出：

- `scope_table`：可比组、主营、纳入理由；
- `valuation_table`：EV/Revenue、EV/Gross Profit、PE/PB、市值、EV；
- `operating_table`：营收、增速、毛利、营业利润、利润率、Rule of 40；
- `data_quality_table`：缺失字段、口径冲突、异常值；
- 对应的 JSON `tables`；
- Markdown 表格文本。

所有数值来自已计算数据集。模型不得修改表格值。

### 4.4 `analyze_peer_structure`

输入 `dataset_id`。固定输出以下结构：

1. 行业价值链与商业模式；
2. 可比组分层与纳入/排除理由；
3. 估值框架与倍数解释；
4. 成长质量与盈利质量；
5. 财务结构与风险；
6. 数据缺口和口径警告；
7. 综合定位。

可选模型叙述只能改写分析文字，不得修改表格、数字、来源和缺失说明。

### 4.5 `run_peer_analysis`

一键编排：

```text
resolve_peer_set
-> fetch_peer_dataset
-> build_peer_tables
-> analyze_peer_structure
-> 固定报告
```

输出：

- `report_markdown`；
- `report_path`；
- `tables`；
- `dataset_id`；
- `artifact_urls`；
- `final_answer_mode = "report"`。

当用户说“做同行分析”“生成可比公司报告”时，Agent 默认调用此 Skill。

### 4.6 `export_peer_report`

输入 `dataset_id` 和格式，输出 Word/PDF。

## 5. 固定报告优先

正式同行分析请求不再由模型自行拼装回答。`run_peer_analysis` 返回完整报告正文，Agent 运行时将该工具标记为终端报告工具：

- 工具执行完成后停止继续取数；
- 将 `report_markdown` 作为最终 assistant 内容；
- 不在其后追加另一份模型总结；
- 右侧产物区同时展示 Word/PDF 和数据集。

自由问答仍使用普通工具循环。

## 6. 表格渲染

Agent API 返回消息时增加：

```json
{
  "role": "assistant",
  "content": "Markdown 原文",
  "content_html": "安全渲染后的 HTML"
}
```

渲染使用现有 `mdrender`，在服务端完成：

- 转义原始 HTML；
- 保留 GFM 表格；
- 禁止脚本和事件属性；
- 不改变 Markdown 原文，复制和导出仍使用原文。

前端对 `content_html` 使用 `innerHTML`，没有该字段时才回退到纯文本。

报告文件增加预览接口或复用会话文件接口，在右侧面板展示可读预览和下载入口。

## 7. 工具兼容

保留 `generate_comps_report` 作为兼容入口，内部转调 `run_peer_analysis`。

新增业务工具：

- `resolve_peer_set`
- `fetch_peer_dataset`
- `build_peer_tables`
- `analyze_peer_structure`
- `run_peer_analysis`
- `export_peer_report`

工具均经过现有注册表和审计日志。

## 8. 报告期与单位

- 用户未指定报告期时使用 `latest_report_period()`；
- 用户未指定交易日时使用当前日期；
- 报告必须显示实际报告期和交易日；
- 金额统一到分析单位，并在表头明确币种和数量级；
- 百分比字段统一为百分数显示；
- 无法确定单位时不生成绝对值结论。

## 9. Agent 提示规则

系统提示增加：

- 明确要求同行分析或报告时，先调用 `run_peer_analysis`；
- 不在报告生成后重写固定章节；
- 可基于 `query_comps_result` 回答后续问题；
- 单表查询使用 `build_peer_tables`，不要自己复制大段原始 Markdown；
- 数据缺失时保留 Skill 返回的警告。

## 10. 测试

- Markdown 表格服务端渲染为 table HTML；
- 原始 HTML/脚本仍被转义；
- `build_peer_tables` 生成四类表格和完整 JSON；
- `analyze_peer_structure` 固定输出七个小节；
- `run_peer_analysis` 返回 report 模式和完整报告；
- AgentRuntime 在终端报告工具完成后不再发起额外总结调用；
- 兼容 `generate_comps_report`；
- 网页显示真实表格和报告预览；
- 真实 MCP 冒烟覆盖同行分析、表格、架构章节和导出。

## 11. 验收标准

用户输入“对物产中大做同行分析”后：

1. 聊天区显示实际 HTML 表格，而不是 Markdown 管道符；
2. 报告包含固定的可比组、估值、经营、财务结构、风险和口径章节；
3. 右侧可以打开报告和下载 Word/PDF；
4. Agent 不另写一套替代结构；
5. 所有数字来自 `dataset_id` 对应的确定性计算结果；
6. 缺失字段和单位问题明确显示。
