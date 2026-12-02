# AI 平台 Demo · 路线图

目标：把「取数 / 制表 / 成文 / 知识库」等能力**全部工具化（skill 化）**，由大模型按需调用，
形成一个可复用于办公会、风控、合同、投后等场景的**通用分析 Agent 平台**。

## 一、现状（已完成）

| 层 | 内容 | 状态 |
|---|---|---|
| 场景 | 金融研究 Agent：自由问答、MCP 取数、确定性计算、按需生成报告 | ✅ 已上线（网页版） |
| 模型层 | 所有模型调用收敛在 `llm.py::_chat` 一个出口，换模型只改 2 个配置项 | ✅ |
| 工具层 | `tools.py` + 动态 MCP 注册：38 个 MCP 只读工具和本地研究/文档工具，统一 schema 与审计 | ✅ |
| 调用路径 | **现有流程已全部改走注册表**（取数、行情、汇率、材料读取都留审计痕迹） | ✅ 本次改造 |
| 入口层 | 网页工作台：口令、任务隔离、并发排队、材料上传、报告导出 | ✅ |

已注册工具（`python -m comps_agent.tools` 可查）：

| 工具 | 用途 | 数据等级 |
|---|---|---|
| `hexin-ifind-*`（38 个） | 同花顺 MCP：股票、港美股、基金、债券、指数、期货、宏观、公告新闻 | public |
| `read_document` | 读取上传材料（Word/Excel/PPT/PDF） | **internal** |
| `write_table` | 制表（CSV） | public |
| `make_chart` | 生成图表（横向柱状 / 折线，SVG） | public |
| `export_report` | 导出报告（Word 标准库生成 / PDF 走 bundled 运行时） | public |
| `generate_comps_report` / `query_comps_result` | MCP 数据 + 确定性计算生成同行比较报告 | public |
| `kb_index` / `kb_search` / `kb_vector` | 本地知识库入库 / 混合检索 / 向量索引运维 | **internal** |

## 二、四阶段路线

### 阶段一：工具化（进行中）

- [x] 工具注册表（schema / 数据分级 / 审计日志）；
- [x] **现有流程改走注册表调用**——一次真实运行产生 34 次带审计的工具调用；
- [x] 补齐产出物工具：`make_chart`（图表）、`export_report`（Word/PDF）；
  报告生成后自动产出 `report.docx` + `report.pdf`，网页端可直接下载；
- [x] **图表内嵌**：`charts/*.svg` 自动渲染为 PNG 并嵌入 Word/PDF（自研渲染器
  `_svg_render.py`，基于 bundled 运行时的 Pillow，不依赖浏览器/qlmanage）；
- [x] **PDF 字体嵌入**：改用可嵌入的 Songti.ttc（含粗体字重）。此前用 reportlab 的
  CID 字体 STSong-Light 只写字体名、不带字形，阅读器替换字体后字宽不匹配会出现字距过窄/
  相邻字重叠；现在 PDF 内嵌 `STSongti-SC-Regular/Bold` 子集，任何阅读器渲染一致；
- [x] **同花顺 MCP 单一数据源**：官方 `ifind-finance-data` Skill、Python/Node 桥接、
  38 个动态工具注册和调用审计；
- [x] 删除腾讯自选股、HTTP iFinD、SEC/Nasdaq 和 DuckDuckGo 适配器；
- [x] MCP 财务、行情、行业、汇率标准化和 TTM/EV 确定性计算；
- [x] 真实 MCP 小型同行比较报告验收；
- [ ] 剩余：XLSX 导出、知识库检索；
- [ ] 知识库工具骨架（`kb_search`）；
- 验收：`python -m comps_agent.tools` 覆盖业务所需的全部能力；每次调用都有审计记录。

### 阶段二：模型自主调用（L2）

- [x] `chat_with_tools()` 支持标准工具调用；
- [x] `AgentRuntime` 完成“模型选工具 → 执行 → 结果回填 → 继续”的闭环；
- [x] 只读工具白名单、每问题最多 8 次调用、完整结果落盘和摘要回填；
- [x] 网页「金融研究 Agent」支持会话、后台任务、自由问答与按需报告。
- [x] Agent 循环迁移到 LangChain `create_agent` + `AgentMiddleware`，保留原有审计与终止语义。

### 阶段三：知识库（本地 RAG，预计 3–4 周）

- [x] **P1 完成**：文档解析 + 表格键值化 + 元数据 + 哈希增量更新（`kb.py`）
  - 支持 docx/xlsx/pptx/pdf/txt/md/csv/tsv/json/html；表格转 `键=值 | 键=值` 行文本
  - 增量：未变跳过 / 变了重编（块数不翻倍）/ 删了清理，均已实测
- [x] **P2 完成**：SQLite FTS5 + BM25 关键词检索
  - 中文切分：单字 + 二元组（原生 `unicode61`/`trigram` 对两字中文 0 命中，实测）
  - 归一化：同义词（营收→收入）+ 时间词展开（去年→2025），解决「去年营收 vs 2025 年营业收入」
  - 实测 12 个查询全部命中（含两字中文、中英混合、编号、数字、多关键词）
- [x] 工具化：`kb_index` / `kb_search` 注册（`scopes=("internal",)`，调用写审计）
- [x] **P3 完成**：内网 Embedding + 向量混合检索
  - `comps_agent/embedding.py`（只调用服务器1 `/v1/embeddings`，无本地模型依赖）；`kb.py` 增 `chunk_vectors` /
    `embedding_meta`，chunk 用内容寻址 `chunk_id` 关联向量，未变块复用向量、删文件同步删向量、
    中断可续算、坏向量自愈、换模型不混用（`KB_VECTOR_AUTO_REBUILD`）；
  - `kb_search` 变为 BM25 + 向量 + RRF，写审计时记录实际检索模式与命中文件；
  - 新增 `kb_vector` 工具（状态/重建）与 `python -m comps_agent.kb` 运维入口；
  - 测试：`tests/` 32 个用例（回归 / 增量 / 失败降级 / 模型切换 / 权限隔离 / 审计 / 离线加载），
    `.venv/bin/python -m unittest discover -s tests -t .`；对照评测与性能数据见 KB_DESIGN 第九节
- [x] **P3 附带**：数据边界开关 `KB_BLOCK_INTERNAL_EGRESS`（默认 0=不改路由）：
    上传材料解析标记为 `internal`，开启后禁止发往公网模型端点
- [ ] **P4 待做**：RAG 引用追踪、权限过滤（接公司账号体系）、四场景模板

### 阶段四：多场景技能包（预计 1–2 月）

每个业务场景 = 一套「prompt 模板 + 工具白名单 + 输出模板」：

| 场景 | 主要工具 | 输出 |
|---|---|---|
| 办公会（行业发展） | 行业数据、搜索、图表 | 行业简报（Word/PPT） |
| 风控审批（审核意见） | 知识库、文档批注、搜索 | 审核意见（Word，带批注） |
| 合同总结 / 修改 | 文档解析、知识库、红线对比 | 摘要 + 修订稿 |
| 投后管理（定期报告） | 财报数据、知识库、制表 | 定期报告（Word/Excel） |

验收：不嵌流程、不自动流转；所有输出标记「AI 生成，需人工复核」，流程推进必须人工点击。

## 三、平台骨架（复用关键）

1. **工具注册表**（`tools.py`）：能力标准化 + schema + 数据分级 + 审计；
2. **模型出口**（`llm.py::_chat`）：唯一模型调用点，支持热切换（云 API ↔ 内网模型）；
3. **数据边界执行点**：什么数据能进模型由代码决定（`scopes` 标记 + 路由规则）；
4. **入口**（`gui.py` + `webui/`）：口令、会话隔离、并发排队、材料上传、报告导出。

## 四、风险与约束

- **数据边界**：工具结果保留 scope 供审计和界面展示，不做强制外传终止；
- **幻觉**：Agent 使用 MCP 选股、资料和新闻工具校验公司；缺失时明确说明，不凭记忆补数；
- **口径**：金融企业（银行/券商/保险）的 EV 倍数已单独识别并从统计中排除（`models.classify_financial` /
  `metrics.median_by_group`），报告给出「估值口径说明」；剩余缺口是行业标签的覆盖面——
  MCP 未返回行业字段时只允许公司名关键字兜底；
- **成本与限流**：自主调用会显著增加 token 消耗，必须设调用上限与排队；
- **可复现性**：自主模式路径不固定，关键结论仍需保留"流程模式"作为审计基线。
