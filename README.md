# AI 平台 Demo（ai-platform-demo）

一个**通用分析 Agent 平台**的 Demo：把取数、计算、制表、成文、知识库等能力做成可注册的
**工具（skill）**，由大模型按需调用；每个业务场景（办公会 / 风控 / 合同 / 投后 …）只需要
配一套 prompt 与工具白名单。

目前已上线的第一个场景是 **可比公司分析（Comps / Peer Analysis）**：给定一句话需求，
输出包含 EV/Revenue、EV/Gross Profit、Rule of 40、增长调整后倍数、并购锚点与情景估值的
Markdown 报告和 SVG 图表；目标公司与可比组由需求解析得出，不绑定行业。

> 平台化路线（工具化 → 模型自主调用 → 知识库 → 多技能编排）见 [ROADMAP.md](./ROADMAP.md)。

## 一、这个 agent 需要哪些能力（skill）

| 能力 | 说明 | 代码位置 |
|---|---|---|
| **工具注册表（skill 化）** | 每个能力声明 名称/说明/参数 schema/数据等级/读写，统一审计 | `tools.py`（`python -m comps_agent.tools` 可查） |
| 目标公司材料解读 | 收集目标公司发来的文件（公司介绍 / 业务说明 / 财务摘要等），先由模型读出目标公司与材料中提到的同行业公司 | `documents.py` + `llm.interpret_documents` |
| 扫描件 / 图片 OCR 兜底 | 本地抽不出可用文字时，把 PDF/图片交给内网 PaddleOCR-VL 网关重试；知识库入库与同行比较的材料读取共用同一套 | `ocr.py` + `documents.py`（见 3.5） |
| 需求解析 | 从一句话里抽出目标公司 / 可比组 / 赛道 / 关注指标（LLM + 规则兜底） | `plan.py` |
| 金融研究 Agent | LangChain `create_agent` 自主选择工具、读取结果、继续追问，需要时生成报告 | `langchain_runtime.py` + `agent_runtime.py` + `agent_api.py` |
| 金融数据采集 | A股、港美股、基金、债券、指数、宏观、公告新闻 | 同花顺 MCP + `mcp_finance.py` |
| 口径对齐 | LTM 跨财年归一、GAAP/Non-GAAP 区分、剔除退市标的 | `data.py` / `report.py` |
| 估值计算 | EV/Revenue、EV/GP、Rule of 40、增长调整倍数、中位数 | `metrics.py` |
| 情景估值 | 隐含 EV / 每股价值 / 相对现价 | `metrics.scenario_implied_values` |
| 可视化 | 倍数对比图、Rule of 40 拆解图、增长-估值气泡图 | `charts.py`（纯 SVG，零依赖） |
| 报告撰写 | 结构化中文投行风格报告 + 来源与免责声明 | `report.py` |
| 公司动态 / 行业数据 | 通过 MCP 公告、新闻和 EDB 工具按需查询 | `mcp_tools.py` + `report.py` |
| 语言/推理（可选） | 结论摘要、分析性文字、综合判断的生成 | `llm.py`（有 `DEEPSEEK_API_KEY` 时启用，默认服务器1 内网模型） |
| 文档转可编辑 Word（版式还原 + 可选脱敏） | PDF / 图片 / Word → `.docx`：数字版 PDF 按逐行坐标还原版式（页边距 / 字号 / 居中标题 / 缩进 / 表格 / 图片），扫描件走 OCR 按结构还原；导出前可遮掉手机号 / 身份证 / 银行卡 / 邮箱 / 统一社会信用代码 / 金额与自定义关键词 | `page_layout.py` + `desens.py`（见 3.6） |
| 交互界面 | 本地网页控制台：金融研究 Agent、知识库问答、OCR 对照、文件脱敏 | `gui.py` + `comps_agent/webui/index.html` |

## 二、架构

```
prompt ──► LangChain create_agent ──► 工具注册表 ──► 同花顺 MCP ──► 确定性计算
                    │                                              │
                    ├── middleware：调用上限 / 审计 / 固定报告终止    ├── charts(SVG)
                    │                                              └── report.md
                    ├── 浏览器 GUI（本地 http.server + 任务线程 + 内联 SVG）
                    └── 生产环境替换为行情/财报 API 适配器
```

Agent 的模型/工具循环由 `langchain.agents.create_agent` 驱动；平台代码通过
`AgentMiddleware` 保留调用次数上限、工具审计、结果落盘和同行报告“一次返回固定报告即结束”
的业务约束。确定性计算、图表和报告模板不经过模型，数字仍可由工具结果完整复核。
旧的 `llm.chat_with_tools()` 仅作为兼容入口保留，Agent 不再调用它。

- `agent.py`：编排入口（CLI）。
- `comps_agent/documents.py`：目标公司材料的收集与解读（纯标准库解析 PDF / Word / Excel / PPT / 文本，交给模型抽取结构化信息）。
- `comps_agent/data.py`：数据源接口 + 离线样例数据（复现参考报告的数字）。
- `comps_agent/plan.py`：需求 → 分析计划（目标公司、可比组、赛道、关注指标）。
- `comps_agent/mcp_client.py` / `mcp_tools.py`：连接官方 iFinD Skill，并把工具注册进统一审计层。
- `comps_agent/mcp_finance.py`：MCP 公司资料、财务、行情、行业与汇率的标准化。
- `comps_agent/finance_math.py`：TTM、市值、EV 和估值倍数计算。
- `comps_agent/agent_runtime.py`：LangChain Agent 的会话编排层（历史消息、系统路由、结果回写）。
- `comps_agent/langchain_runtime.py`：LangChain 模型/工具适配器与 middleware（调用上限、审计、固定报告终止）。
- `comps_agent/agent_api.py` / `agent_session.py`：会话、后台任务与产物持久化。
- `comps_agent/metrics.py`：纯函数估值计算，结果可审计。
- `comps_agent/charts.py`：零依赖 SVG 图表。
- `comps_agent/report.py`：确定性报告生成。
- `comps_agent/llm.py`：叙事/抽取层（OpenAI 兼容接口，默认接入服务器1 内网 LLM，保留标准库 `urllib` 实现）。
- `comps_agent/gui.py`：本地网页 GUI（标准库 `http.server`，后台线程跑任务，`/api/*` 接口）。
- `comps_agent/webui/index.html`：单文件前端（内联 CSS/JS，无 CDN）。
- `comps_agent/mdrender.py`：极简 Markdown→HTML 渲染器（GUI 用，零依赖）。

## 三、运行

> **输入驱动**：agent 会先把你的需求解析成「目标公司 + 可比组」的计划，再按这个计划取数。
> 目标公司完全由你的输入决定——不会出现「问 A 公司、答 B 公司」的情况；无法覆盖的字段会
> 在报告里标成 n/a 并注明原因，而不是悄悄换一份现成报告。

Agent 运行时依赖 LangChain（Python 3.10+）；确定性计算、文档解析和网页服务仍只依赖标准库。
首次部署先安装依赖：

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

已有 `.venv` 时只需确认其中包含 `langchain`、`langchain-openai` 和 `langgraph`。

Windows 不需要手工执行上面的命令：双击 **`start-web-windows.bat`** 即可。即使电脑上
**没有安装 Python 或 Node.js**，首次启动也会自动准备项目专用运行环境，然后创建 `.venv`、
安装运行依赖、生成 `.env`、检查服务器1 模型网关，并启动局域网网页版。

### 3.1 图形界面（推荐）

```bash
python gui.py                 # 或 python agent.py --gui
```

会自动在浏览器打开 <http://127.0.0.1:8765/>（macOS 也可直接双击 `启动GUI.command`）。

> **启动方式决定知识库能力**：请用 `.venv/bin/python gui.py`（或直接双击 `启动GUI.command` /
> `启动网页版.command`，两个脚本都会优先用 `.venv`）。若用系统 `python3` 启动，页面功能都在，
> 但知识库页顶部会提示「向量未就绪」，检索退化为纯关键词 BM25——向量依赖装在 `.venv` 里，
> 而判断是**按当前服务进程的解释器**做的。两个脚本都会在终端打印用的是哪一个。

界面能力：

- **模块入口**：顶栏提供金融研究 Agent、知识库问答、OCR 对照和文件脱敏四个页面；同行比较由 Agent 的 Skill 统一提供。
- **对话式研究**：Agent 默认入口支持多轮追问，文件可在提问时一起上传；回答、表格和图表都保存在对应会话中。
- **同行比较**：直接要求 Agent 做同行分析即可调用取数、计算、制表、架构分析、作图和报告 Skill。
- **知识库**：上传文件入库后可直接提问，AI 依据知识库内容回答并逐条给出引用。

> **关于泛化**：GUI 不绑定任何公司或行业——占位提示词、预设模板、报告渲染都是目标无关的。
> 「实时联网数据」（默认）会先解析你的需求，再按目标公司取数；拿不到权威数据（非美股、未上市）
> 的公司会走搜索 + 模型抽取，并在报告里标注来源与缺口。

常用参数：

```bash
python gui.py --port 8800        # 换端口（0 = 随机空闲端口）
python gui.py --no-browser       # 不自动开浏览器
python gui.py --out output/agent_sessions   # Agent 会话目录
```

> GUI 只监听 `127.0.0.1`，仅本机可访问；关闭终端窗口或按 `Ctrl+C` 即停止。

### 3.2 办公室共享（局域网网页版）

让同事在**同一办公网络**里用浏览器直接用（推荐先设访问口令）：

```bash
python gui.py --lan --token 你的口令        # 绑定 0.0.0.0 并开启口令
```

启动后终端会打印同事可访问的地址，例如：

```
· 本机地址：http://127.0.0.1:8765/
· 同事访问：http://192.168.1.23:8765/?token=你的口令
```

把这个带 `?token=` 的链接发到群里，同事点开即用（口令会写进 cookie，之后不用再输）。
macOS 直接双击 **`启动网页版.command`**，Windows 双击 **`start-web-windows.bat`**：
两条路径都会自动生成临时口令（或在 `.env` 里设置 `COMPS_GUI_TOKEN` 固定口令）并打印分享链接。
`--lan` 且未给口令时会自动生成 `comps-xxxxxx` 并打印；要完全开放加 `--no-auth`。

**Windows 一键启动说明**

1. 确认 Windows 能访问内网模型网关 `http://10.128.67.9:30031/v1`；不在公司网络时先连 VPN。
2. 双击 `start-web-windows.bat`。首次运行会自动完成：
   - 没有 Python 时，从 python.org 下载 Python 3.12，并校验官方 Authenticode 签名后安装到
     项目内的 `.bootstrap`；不会修改系统 PATH，也不需要管理员权限；
   - 没有 Node.js 时，从 nodejs.org 下载官方 LTS 便携版，用官方 SHA256 清单校验后解压到
     `.bootstrap`；只对本次启动进程生效；
   - 创建项目专用 `.venv`，后续启动不再依赖系统 Python 包；
   - 安装 `requirements.txt` 以及 `numpy`、`pypdf`、`pdfminer.six`、`PyMuPDF`；若包被删除
     或损坏，启动时会自动检测并重新安装；
   - 若没有 `.env`，从 `.env.example` 生成并打开记事本；
   - 检查 `.env` 中 LLM、Embedding、OCR 三个 Key 是否已填写；
   - 自动安装项目内置的 iFinD Skill（已有配置和 Key 不会被覆盖）；
   - 检查服务器1 的 `/v1/models`、Node.js 和 iFinD Skill，并打印诊断结果；
   - 启动网页版并打印带访问口令的「同事访问」链接。
3. 首次弹出记事本时，把三处 `<服务器1 APIKey>` 替换成同一个真实 Key，保存并关闭记事本，
   安装和启动会自动继续。

> **自动下载仍需要网络**：首次部署必须能访问 `python.org`、`nodejs.org`、pip 源和
> `10.128.67.9:30031`。公司网络限制外网时，可先配置 `HTTPS_PROXY` 与内部
> `PIP_INDEX_URL` 镜像，或预先安装 Python/Node.js 后重试。
>
> 官方 iFinD Skill 已内置在 `vendor/ifind-finance-data`，首次启动会自动安装到本机。旧版
> `.doc/.xls/.ppt` 转换仍需要另行安装 LibreOffice，内网 VPN 也必须由电脑使用者配置。
>
> 不建议把 macOS 的 `.venv` 拷到 Windows，Windows 必须在自己的机器上重新创建虚拟环境。

**换一台电脑部署（比如换成自己的笔记本）**需要准备：

1. **整个项目代码文件夹**；`.env` 可以带上（里面是服务器1 内网模型 Key，别外传），也可以在
   首次启动时按提示填写。多人共享使用建议单独申请一个内网 Key；
2. Windows 电脑可直接双击 `start-web-windows.bat`，无需预先安装 Python 或 Node.js；首次启动会
   自动下载并校验运行环境。macOS 电脑仍需自行准备 Python 3.10+；
3. 首次启动时要能访问 python.org、nodejs.org、pip 源和内网模型网关；项目内置的
   `ifind-finance-data` Skill 会自动安装，MCP 密钥保存在本机 Skill 配置中；
4. 不需要拷 `.cache/` 和 `output/`，程序会自动生成。

长期挂在办公室机器上：

```bash
nohup .venv/bin/python gui.py --lan --token 你的口令 > /tmp/comps-gui.log 2>&1 &
caffeinate -i &     # macOS：防止跑任务时机器休眠（可选）
```

几个使用约定：

- **访问口令**：不设 `--token` 时局域网内任何人都能打开并发起任务（会消耗你的 API key），
  所以终端会打印一条 ⚠️ 提醒。口令只防误入，不是加密，别把它当安全边界。
- **会话归属**：每个人只看到自己的 Agent 会话和上传文件；回答内的文件链接只对当前会话有效。
- **防火墙**：首次启动 macOS / Windows 可能询问是否允许 Python 接受传入网络连接，选**允许**；
  没弹出但同事连不上时，去系统防火墙设置里放行 Python 或 8765 端口。
- **超出局域网**（跨网段/外网）：不要直接端口映射到公网。要么放在公司内网 VPN 里，
  要么加一层带 HTTPS 和账号体系的反向代理（如 Nginx + Basic Auth），否则等于把 API key 敞开。

### 3.3 命令行

```bash
python agent.py "帮我做 XX 公司的同行分析，可比公司包括 A、B、C"
```

默认走「解析需求 → 联网取数」这条路径，输出到 `output/report.md`，图表在 `output/charts/*.svg`。

如果目标公司提供了材料，可以让 agent 先读材料再分析（材料里提到的同行业公司会自动并入可比组）：

```bash
python agent.py "帮我做 XX 公司的同行分析" --files 公司介绍.pdf 业务说明.docx 财务摘要.xlsx
```

> 材料解析使用 Python 标准库：`docx / xlsx / pptx` 直接解 zip 里的 XML；PDF 若装了 `pypdf`
> （或 `PyPDF2` / `pdfminer`）优先用它们，否则走内置兜底解析（扫描版 / 图片型 PDF 取不到文字，
> 报告里会标注「未读取」并提示换文字版）。旧版 `.doc/.xls/.ppt` 会优先尝试 LibreOffice /
> macOS `textutil` 转换；没有转换器时退回 OLE 文本兼容解析，可能不完整。
> 没配服务器1 模型 Key（`DEEPSEEK_API_KEY`）时，材料只做原文摘录、不做结构化抽取。

可选启用模型生成「结论摘要 / 分析性文字 / 综合判断」（数字与表格仍由代码计算）。
默认接入服务器1 的内网模型网关；LLM、Embedding、OCR 共用同一个 Key。变量名沿用
`DEEPSEEK_*`，仅为兼容已有代码：

```bash
export DEEPSEEK_API_KEY=<服务器1 APIKey>
export DEEPSEEK_BASE_URL=http://10.128.67.9:30031/v1
export DEEPSEEK_MODEL=Qwen36-35B-A3B-QxJr
python agent.py "..." --llm
```

可选环境变量：

| 变量 | 说明 | 本部署值 |
|---|---|---|
| `DEEPSEEK_API_KEY` | 服务器1 内网模型 API Key | — |
| `DEEPSEEK_BASE_URL` | OpenAI 兼容接口地址 | `http://10.128.67.9:30031/v1` |
| `DEEPSEEK_MODEL` | 对话模型名 | `Qwen36-35B-A3B-QxJr` |
| `KB_LLM_MODEL` | 知识库问答专用模型；需输出正文，推理型模型可能耗尽额度导致正文为空 | `Qwen36-35B-A3B-QxJr` |

服务器1 当前使用的三类模型：

| 能力 | 模型 | 配置变量 |
|---|---|---|
| LLM / 知识库问答 | `Qwen36-35B-A3B-QxJr` | `DEEPSEEK_MODEL` / `KB_LLM_MODEL` |
| 向量化 | `Qwen3-Embedding-8B-o9w2` | `KB_EMBEDDING_MODEL` |
| OCR | `PaddleOCR-VL-15-wZUI` | `COMPS_OCR_MODEL` |

> `--llm` 只是把「确定性底稿」交给模型重写分析性/总结性文字；所有表格、倍数、百分比、
> 情景表、图与免责声明都会要求模型逐字保留，避免数字漂移。未配置 key 时 `--llm` 会自动
> 退回确定性模板。

### 3.4 本地知识库（BM25 + 向量混合检索）

知识库工具把内部资料按项目分类索引到本地 SQLite（`kb/projects/<分类>/index.db`），检索走
「关键词（FTS5 + BM25）+ 向量」两路召回，再用 RRF（倒数排名融合）合并。向量固定调用服务器1
的内网网关 `Qwen3-Embedding-8B-o9w2`；本项目不加载本地向量模型，也不下载 torch 权重。
`KB_EMBEDDING_BASE_URL` 留空只会关闭向量召回，不会切换到本地模型。

```bash
# 1) 项目虚拟环境（Windows 使用 .venv\Scripts\python.exe）
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -r requirements.txt

# 2) 在 .env 配置内网 Embedding 网关
#    KB_EMBEDDING_BASE_URL / KB_EMBEDDING_API_KEY / KB_EMBEDDING_MODEL
#    KB_EMBEDDING_MODEL=Qwen3-Embedding-8B-o9w2

# 3) 入库 + 检索（也可直接调用 agent 工具 kb_index / kb_search）
.venv/bin/python -m comps_agent.kb --index ./我的资料 --category 投后 --status
.venv/bin/python -m comps_agent.kb --rebuild-vectors        # 只补缺失/过期的向量
.venv/bin/python -m comps_agent.kb --rebuild-vectors --force # 换模型后全部重算
.venv/bin/python -m comps_agent.kb --migrate                # 老版单库按 project 拆成分类库（幂等）
.venv/bin/python -c "from comps_agent import kb; print(kb.search_scope('回款变慢', top_k=3))"
```

`kb_vector status` 会显示 `provider=gateway`、网关地址和实际向量维度
（Qwen3-Embedding-8B 为 4096）。网关不可达、鉴权失败或模型名不匹配时，向量路径会明确
报错，并按 `KB_VECTOR_FALLBACK_TO_BM25` 决定是否降级到 BM25；不会伪造向量结果。

**换向量模型后必须重建一次**：`model_key` 变了，旧向量不会被混用。
`.venv/bin/python -m comps_agent.kb --rebuild-vectors --force`（或在页面/工具里执行
`kb_vector rebuild`）。

工具（均标记 `internal`，调用写审计 `output/tool_calls.jsonl`，含调用者、检索模式、命中文件）：

| 工具 | 用途 |
|---|---|
| `kb_index` | 入库/增量更新（哈希增量；未变的块复用已有向量），`category` 指定入库到哪个分类知识库（留空 = 未分类） |
| `kb_search` | 统一检索入口：`retrieval=auto/hybrid/bm25/vector`；`category` 留空 = 全局搜索所有分类，支持 `kind` 过滤 |
| `kb_vector` | 向量索引 `status` / `rebuild`（只动向量，不动原文与关键词索引） |

**Excel / CSV / Word 结构化查询**：入库时除文本块外，还会把每个工作表或原生 Word
表格保存为表头、类型化单元格和行级记录（原始值 + 展示值）。Word 表格直接读取
OOXML 的 `w:tbl → w:tr → w:tc`，不经过 OCR。行业、年份、项目名称、金额范围、空值、
列表和计数等问题会优先生成受校验的查询计划，由 SQLite 参数化执行并返回完整数量；
结果响应中的 `query_mode="structured"` 表示没有使用 Top-K 或模型自行计数。

**报表结构预览**：知识库状态区新增「查看报表结构」，直接读取本地 `index.db` 中的
`table_sources / table_columns / table_records`，按分类、期间和报表类型列出行列数与完整表头，
点开即可看到按原表顺序保存的全部行。资产负债表的左右并排栏位会显示为「第1栏 / 第2栏」，
不再暴露内部的 `项目_2` 列名。预览接口 `/api/kb/tables`、`/api/kb/table?id=...`
只读本地结构化索引，不重新解析文件、不调用 OCR，也不会补算向量。

**跨期报表比较**：表格块会保留真实工作表名、报表类型和期间（如
`报表日期=2025-06-30`）。问题点名多个期间时，问答会整表取回对应期间，而不是依赖 Top-K
碰运气；单点事实只取点名的期间和报表类型，再按固定字符预算装配上下文。`24年 / 25年`
会归一化为四位年份；只写“2024年”时优先解析到该年的年末报表，避免误取 6 月中期数。
单期科目事实直接保留“本期 / 本年累计 / 期末 / 期初”等全部金额口径。实现细节见
[KB_DESIGN.md](./KB_DESIGN.md) 9.9。

知识库回答默认整理为「结论 / 关键分析 / 关注点」。跨期报表问题还会追加程序计算的
科目对比表、变化额和变化率，并为可比报表生成柱状图；期间累计指标会明确提示口径
不可直接同比。实现细节见 [KB_DESIGN.md](./KB_DESIGN.md) 9.10。

跨期对比不维护固定科目白名单：优先按规范化科目标签对齐，`合计 / 总计` 做通用归一化；
不用会随报表版本变化的「行次」作为跨期主键。默认表只展示问题点名科目，没有点名时才按
实际变化额选择，并保留一个默认折叠的「展开全部可比科目」。完整科目表只用于页面展开，
不进入模型上下文，避免上下文膨胀和模型重新计算。

网页版问答走 `/api/kb/ask/stream` 的 SSE 流式输出：先返回检索状态，再逐段显示模型正文，
最后用完整结果替换为带 Markdown、对比表、图表和可点击引用的版本。模型只返回推理内容、
正文为空时不会再显示成“没有结论 + 上百条引用”：问答会明确报错原因，并且只列前 5 条
关键原文，完整召回仍保留在默认折叠的「引文来源」中。

每条回答下方可以直接导出或归档：

- **Word 报告**：问题、完整回答、全部期间对比表、柱状图和已引用来源，由
  `POST /api/kb/export` 生成 `.docx`；
- **Markdown / 对比 CSV**：Markdown 保留可编辑正文和表格；CSV 包含每期原值、相邻期
  变化额与变化率，可直接用 Excel 打开；
- **存入知识库**：把同一份 Word 报告直接写入当前回答所属分类，并立即建立索引
  （`POST /api/kb/archive`）。报告首部标注“由知识库问答生成”，避免后续检索时误当成原始底稿。

规则无法规划时可设置 `KB_TABLE_LLM_PLANNER=1` 允许模型生成受字段/操作符白名单校验的
JSON 计划；模型不直接生成或执行 SQL。非结构化问题继续走 BM25 + 向量混合检索。

配置集中在 `.env` / 环境变量（完整清单见 `.env.example`）：`KB_VECTOR_ENABLED`、
`KB_EMBEDDING_BASE_URL`、`KB_EMBEDDING_API_KEY`、`KB_EMBEDDING_MODEL`、`KB_EMBEDDING_BATCH_SIZE`、
`KB_VECTOR_TOP_K`、`KB_BM25_TOP_K`、`KB_RRF_K`、`KB_VECTOR_FALLBACK_TO_BM25` 等。
其中 `KB_RRF_BM25_OR_WEIGHT`（默认 0.5）控制"关键词没有精确命中、放宽匹配(OR)时"那一路的权重：
放宽匹配的名次本身不可信，降权可避免无关段落被排到引用第一条（实测见 KB_DESIGN 9.7）。

**关掉向量检索**：`KB_VECTOR_ENABLED=0` —— BM25 路径保持不变，`kb_search` 会在结果里
注明实际用的是哪种检索模式。

**故障排查**：

| 现象 | 处理 |
|---|---|
| `kb_search` 结果里 `retrieval: bm25` + 网关告警 | 检查 `KB_EMBEDDING_BASE_URL`、VPN/内网连通性和 `KB_EMBEDDING_API_KEY`；若 `KB_VECTOR_ENABLED=0`，BM25 是预期行为 |
| 网关返回 HTTP 401 / 403 | 更新 `.env` 中的 `KB_EMBEDDING_API_KEY`，然后重启网页服务或重新发起任务 |
| 网关返回模型不存在 | 核对 `KB_EMBEDDING_MODEL=Qwen3-Embedding-8B-o9w2`，并确认服务器1 已加载该模型 |
| 警告「向量索引不完整 / 覆盖 xx%」 | `.venv/bin/python -m comps_agent.kb --rebuild-vectors`（失败可安全重试） |
| `kb_vector status` 显示 `reason: 向量索引与当前模型/配置不一致` | 换过模型：`--rebuild-vectors --force`（旧向量会被清除，不会与新向量混用） |
| 第一次检索慢或超时 | 首次调用可能包含网关冷启动；检查内网带宽，必要时降低 `KB_EMBEDDING_BATCH_SIZE` 或提高 `KB_EMBEDDING_TIMEOUT` |
| 依赖装不上（网络受限） | 只需安装 `requirements.txt` 中的解析/索引依赖；不再需要下载 torch、sentence-transformers 或本地模型 |
| **引用出来的原文是乱码** | 见下面「解析质量」一节：装 pypdf 后重新入库，扫描件则启用内网 OCR 后重新入库 |

**解析质量（重要）**：PDF 如果使用**子集字体 / CID 编码**（很多中文合同、扫描件、排版软件导出的 PDF 都是），
或者根本是扫描件，抽取出来的可能是"看着有内容、其实是字形码"的乱码。知识库做了两道闸：

1. **入库质量闸**：解析出的正文先做可读性体检（坏字符 = 替换符/控制符/私用区码位占比）。
   坏字符超过 6%、或有效字符占比低于 30%，就判定解析失败：**不写入索引**，文件备注里写明原因，
   页面「已入库文件」会显示橙色的 `解析异常` 标签（鼠标悬停看具体原因）。
2. **问答质量闸**：就算库里已经躺着老版本索引的乱码，问答也会先检查命中片段的可读性；
   不达标就不调用模型，直接返回「命中的片段无法正常识别 + 建议（OCR / 装 pypdf / 换关键词）」，
   不会再把乱码当"原文引用"发给模型，也不会得到"无法辨识"这种没有信息量的回答。

处理办法（按优先级）：**配好 OCR 兜底后重新入库**（见 3.5）→ 装 `pypdf` 后重新入库 →
或者提供文字版文件。装了解析库不需要手动删库：索引里记了「解析器指纹」，解析能力变化后
会**自动重新解析**原文未变的文件；`ocr.signature()` 也算进指纹，所以 OCR 服务从"没接"
变成"接上了"、或者引擎版本升级，同样会触发重解析。

**实测（本机 MacBook Air，16GB，CPU；合成测试语料 12 个文档 / 26 个块）**：模型加载
≈2.0s、26 块首次入库 0.14s、单次检索 BM25 0.4ms / 向量 3.6ms / 混合 3.5ms、进程峰值
RSS ≈550MB、`index.db` 220KB。语料小，召回差异体现在 MRR 上（语义型查询 BM25 0.64 →
混合 0.92）。完整对照与限制见 [KB_DESIGN.md](./KB_DESIGN.md) 第九节。

> 数据边界：知识库检索结果属于 `internal`，按设计只应进本地/内网模型。当前 `llm.py` 里
> 上传材料解析（`interpret_documents`）已标记为 `internal`；设置 `KB_BLOCK_INTERNAL_EGRESS=1`
> 可让该类调用在目标是公网端点时直接报错（默认 0 = 沿用改造前行为，不做静默改变）。

#### 网页版知识库问答（GUI 顶栏「知识库问答」Tab）

不用命令行也能用：`python gui.py`（或双击 `启动网页版.command`，它会优先用 `.venv`），
顶栏切到「知识库问答」。

页面上能做的事：

| 区域 | 功能 |
|---|---|
| 知识库状态 | 分类数 / 文档数 / 文本块数 / 结构化表数与行数、向量就绪与覆盖率、模型与本地路径；`刷新` / `重建向量索引` / `强制全量重建`；`查看报表结构` 可直接核对表头与全部行 |
| 上传文件进知识库 | 拖拽文件或**整个文件夹**（也可点「选择文件夹」），会递归读取所有子文件夹。常见文档（PDF / Word / Excel / PPT / 图片 / 文本 / Markdown / CSV / HTML / RTF / ODF / EPUB / OFD / 邮件）都会尝试解析；压缩包（zip/tar/gz/7z/rar）自动安全展开，旧版 Office（.doc/.xls/.ppt/.wps/.et/.dps）优先用 LibreOffice 或 textutil 转换。文件夹名自动填入「项目分类」，树形目录结构保留在 `materials/` 下，不同子目录的同名文件不会互相覆盖；同一相对路径再次上传视为更新，大批量文件夹会自动分批提交 |
| 已入库文件 | 按相对路径列出每个文件及所属分类；网页上传的文件右侧有 `×` 可删除（只删该分类的索引，原内容立刻检索不到） |
| 右侧问答框 | 一整块固定的长问答框（高度贴合视口，问答按时间往下累积，内容在框内滚动向下查看，输入区固定贴在框底）。输入问题（⌘/Ctrl + Enter 发送）→ 服务器先用 BM25 + 向量检索，再把命中的片段交给模型组织回答，逐条标注 `[1][2]` 引用；引用列表默认只显示「编号 + 来源文件 + 章节」和是否被引用的标记，点文件名展开下拉框才显示该片段的完整原文、关键词排名 / 向量排名 / 融合分（点正文里的 `[n]` 也会直接展开对应条目） |

问答区的几个开关与提示：

- **用模型生成结论**：勾上 = 模型基于检索结果写结论；不勾 = 只返回检索到的原文片段（不生成结论）。
  没配服务器1 模型 Key（`DEEPSEEK_API_KEY`）时会自动退化成「只给原文片段」。
- **知识库 / 检索模式 / 条数**：下拉框第一项固定是「全局搜索（所有知识库）」，忘了文件放哪个分类时直接用它；
  选具体分类则只在该分类的库里检索，召回范围更小、更快，也不会串到别的项目资料。
  检索方式和命令行一致（`自动 / 混合 / 仅关键词 / 仅向量`）。
- **「条数」是召回数量，不是答案条数**：它决定每次从库里取多少片段（3/5/8）交给模型、并显示成引用卡片。
  检索总是取"最接近的 N 条"，**资料里没有相关内容时也会返回 N 条**，所以要看清每张引用卡片上的标记：
  `已被回答引用` = 模型确实用它作为依据；`仅召回·未使用` = 只是这次检索里比较接近的候选，不是答案依据。
  一条都没被引用，基本可以判定知识库里没有能回答这个问题的内容。
- **数据边界提示条**：如果模型端点是公网地址，页面会明确提示「检索到的知识库正文会随问题一起发往该端点」；
  设置 `KB_BLOCK_INTERNAL_EGRESS=1` 后，问答只返回原文片段、不把正文发出去（页面会显示拦截原因）。
- **回答卡片底部**会写清本次实际用了哪种检索模式（混合 / 仅关键词 / 仅向量）、命中块数、向量覆盖率，
  以及「模型结论」还是「未用模型：仅原文片段」——不会假装用了模型。
- **横线是零值，空白才是缺失**：金额/余额栏中的 `-`、`—`、`–` 按 `0.00` 处理；
  空白、`/`、`N/A`、`不适用` 显示为「缺失（非0）」，不计算变化额/变化率，也不进入图表。
- **报表问题不依赖 Top-K 碰运气**：显式点名报表、给出期间，或提出比较/分析类问题时，
  系统按资料自身的报表类型和日期整表扫描；没有日期就覆盖全部已入库财务报表期间。
  查询侧不靠「货币资金 / 净利润 / 偿债能力」等词表猜报表类型，因此换一种问法不会失效。

### 3.5 扫描件 / 图片：内网 OCR 兜底

本地解析拿不下的时候（扫描件没有文字层、PDF 子集字体抽出乱码、只有水印的电子签章件），
可以把**原始字节**交给服务器1 的 PaddleOCR-VL 网关再做一次。当前只保留这一条内网 OCR
链路，不再启动或调用任何本地 OCR 服务。知识库入库与同行比较的材料读取
共用同一套网关：

- **知识库入库**（`kb_index`）：扫描件 PDF 在入库前会走 OCR，结果同样过一遍可读性体检；
- **同行比较的目标公司材料**（`read_document`）：PDF 和**图片**（png/jpg/tif/bmp/webp）
  都能读，OCR 来源与耗时写进报告「目标公司提供材料解读」表的**备注列**
  （`OCR 兜底（paddleocr-vl:PaddleOCR-VL-15-wZUI，N 页，…）`）。

**触发条件是“本地失手”，不是“所有文件都发”**：本地能正常抽出可用文字的文件绝不会调用
内网服务。OCR 回来的文本还要过同一道质量闸，不合格就退回“解析失败”，不会把半成品塞进
索引或喂给模型。

网关模式先用 PyMuPDF 把 PDF 逐页渲染成 PNG，再逐页调用 PaddleOCR-VL；图片则直接
base64 发送。配置项如下：

```bash
# 不配 COMPS_OCR_URL 就完全关闭，行为与没有它时完全一致
COMPS_OCR_URL=http://10.128.67.9:30031/v1
COMPS_OCR_TOKEN=<服务器1 APIKey>      # Authorization: Bearer <Key>
COMPS_OCR_MODEL=PaddleOCR-VL-15-wZUI
COMPS_OCR_MAX_TOKENS=8192             # 单页输出上限
COMPS_OCR_DPI=200                     # 扫描件渲染 DPI
COMPS_OCR_MAX_PAGES=0                 # 0 = 单文件不限页；正数可用于主动限流
COMPS_OCR_TIMEOUT=0                   # 0 = 不限总时长
COMPS_OCR_CACHE=                      # 默认 <仓库>/.cache/ocr
COMPS_OCR_ALLOW_PUBLIC=0              # 1 = 允许发往公网端点（默认只允许内网 / 组网地址）
```

PDF 渲染依赖已列入 `requirements.txt`；没装 PyMuPDF 时图片仍可识别，PDF 会返回
「gateway OCR 需要 PyMuPDF」而不是静默失败。

几个容易踩的点：

- **知识库默认不限制单个文件的页数。** `COMPS_OCR_MAX_PAGES=0` 会处理整份扫描件；
  旧环境若显式配了正数，该值仍会生效，需要改成 0 才会取消。
- **服务在不在线不影响主流程。** 不可达时行为与没有 OCR 时一致（本地该怎么失败就怎么失败，
  并给出可操作的原因）。`ocr.signature()` 只由模型、提示词和 token 预算决定，不探测网络；
  避免服务暂时不可达时把靠 OCR 入库的文件误判成需要清空重解析。
- **同一份文件不会重复打 OCR。** 结果按「文件哈希 + DPI + 页数策略」缓存，命中还要求引擎
  指纹一致，所以模型或提示词升级后旧结果自动失效。
- **数据边界。** 默认只允许发往内网 / Tailscale 组网地址（`100.64.0.0/10` 也算内网），
  要发往公网端点必须显式设 `COMPS_OCR_ALLOW_PUBLIC=1`。

> 知识库现在会尝试所有普通文件，不再按扩展名白名单丢弃：图片（png/jpg/tif/bmp/webp/gif）
> 走 OCR；RTF / ODF / EPUB / OFD / EML / MHT / iWork 预览版有内置解析；压缩包递归展开；
> 旧版 Office 需要本机有 LibreOffice 或 macOS `textutil`，没有转换器时会退回 OLE 文本兼容解析
> （可能不完整）。加密压缩包、DRM 文件、纯二进制可执行文件等无法提取正文的，仍会以
> 「解析异常」记录在文件列表里并写明原因，而不是静默消失。

### 3.6 文件脱敏：结构化提取 → 可编辑 Word（版式还原）

GUI 顶栏的 **「文件脱敏」**：把一份 PDF / 图片 / Word 变成**能在 Word 里继续编辑**的
`.docx`，版式尽量贴回原稿；需要的话，导出前先把敏感信息遮掉。

页面上能做的事：

| 区域 | 功能 |
|---|---|
| 选择文件 | 拖拽或点选，一次一份（PDF / 图片 / Word / 文本）；`强制走 OCR` 让数字版 PDF 也用 OCR 结果重建 |
| 还原方式 | `流式排版`（默认，段落 + 真表格，改起来顺手）/ `绝对定位`（每行按原坐标浮动，最像原稿） |
| 脱敏（可选） | 手机号 / 身份证 / 银行卡 / 邮箱 / 统一社会信用代码 / 金额，外加自定义关键词；`打标签`（`[手机号]`）或 `保留头尾`（`138****5678`）；可勾选在 Word 里用黄色底纹标出被遮位置 |
| 转换结果 | 提取方式、页数、段落 / 标题 / 表格 / 图片数量、脱敏命中统计与遮罩后的样例（不回显原值） |
| 版面预览 | 与导出的 Word 是同一份模型渲染出来的，被遮掉的位置在预览里高亮 |
| 下载 .docx | 文件名沿用原文件；下载链路与产出目录见下 |

**三条提取路径，保真度不一样，页面会明确标出用的哪一条：**

| 来源 | 怎么还原 | 保真度 |
|---|---|---|
| 数字版 PDF | pdfminer 读到**逐行坐标**：页面尺寸、页边距、字号、粗体、居中 / 右对齐、缩进、行距、表格边框线、内嵌图片 | 高 —— 「格式和原 PDF 尽量一样」主要指这条路 |
| 扫描件 / 图片 | 本地没有文字层 → 走 3.5 的内网 OCR，拿结构化 Markdown 按标题 / 段落 / 表格层级还原 | 中 —— 内容与层级对得上，行位置不逐行对齐 |
| Word / 文本 | 本来就没有版式坐标，按结构还原 | 结构级 |

两条路径导出的是同一套 OOXML（标准库 `zipfile` 手写，与 `export.py` 同一做法，零第三方依赖）：

- **一页一个节**：页面尺寸 / 页边距照抄原稿，分节符天然形成原来的分页；
- 表格是真表格（列宽来自原稿的列边界，表头加粗），图片按原位尺寸内嵌；
- 字体走 `Times New Roman` + 宋体（标题用黑体），字号按原稿的磅值写回；
- `absolute` 模式下文字用浮动框架（`framePr`）定位、表格用 `tblpPr`、图片用 `wp:anchor`，
  都锚在页面上，逐行贴合原稿。

命令行 / 模型侧走同一个能力（工具 `document_to_docx`，审计记录进 `output/tool_calls.jsonl`）：

```bash
# 直接转换
python -c "from comps_agent import tools; print(tools.value('document_to_docx', \
  path='合同.pdf', out_path='合同-可编辑.docx'))"

# 导出前脱敏（保留头尾 + 黄色底纹标注）
python -c "from comps_agent import tools; print(tools.value('document_to_docx', \
  path='合同.pdf', out_path='合同-脱敏.docx', rules=['phone','idcard','bank'], \
  keywords=['项目代号'], style='partial', mark_masks=True))"
```

HTTP 接口（GUI 用的就是它们）：

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/desens/options` | 规则清单、遮蔽方式、还原方式、OCR / pdfminer 是否就绪 |
| POST | `/api/desens/convert` | 入参 `{files, rules, keywords, style, mode, mark_masks, force_ocr, use_cache}`，返回预览 HTML + 统计 + 下载地址 |
| GET | `/api/desens/files/<job_id>/<文件名>` | 下载产出的 `.docx`（中文名按 RFC 5987 编码，路径做了越界校验） |

产出落在 `output/desens/<时间戳>-<随机串>/`，与同行比较的任务目录分开，便于按次清理。

几个要说清的边界：

- **脱敏是"改写文本"，不是"涂黑原稿"**：它按规则替换版面模型里的文字（正则 + 左优先不重叠），
  原始文件不会被改动，也不做图片内文字的识别与遮盖（图里的字要遮请在原稿上处理）。
  金额规则只在带币种符号或「元 / 万元 / 亿元」时才命中，避免把普通数字全遮掉。
- **扫描件拿不到坐标**：内网 PaddleOCR-VL 网关只回结构化 Markdown，没有逐行 bbox，所以
  扫描件只能做「结构还原」；数字版 PDF 仍按本地坐标还原版式。
- **坐标还原不是像素级复制**：字体替换（原稿是嵌入子集字体）、行距取整、表格列宽取整
  都会带来几个点的偏差；复杂的多栏 / 表单类版面建议用 `绝对定位` 模式，或在 Word 里微调。
- **没有 Unicode 映射的字形**：原稿用子集字体时，个别字符会被 pdfminer 读成 `(cid:NNN)`。
  只有最确定的一个（项目符号 `(cid:127)` → `•`）会被还原，其余原样保留，并在页面「说明」
  里写明有几处——不猜字形，免得把内容改错。
- 只处理**单份文件**：一次一份，避免产出物与来源对不上号。

## 四、同花顺 MCP 数据链路

当前版本的外部金融数据只来自同花顺 iFinD MCP。旧的 HTTP iFinD、腾讯自选股、
SEC EDGAR、Nasdaq 行情和 DuckDuckGo 搜索适配器均已删除。

前置条件：

- Node.js 14+；
- 项目已内置官方 `ifind-finance-data` 1.6.0，首次启动会自动安装；也可双击
  `install-ifind-skill.bat` 手动安装/修复；
- 启动网页后，在右上角「iFinD 设置」填写每个使用者自己的 MCP API Key。

默认 Skill 目录：

```text
~/.codex/skills/ifind-finance-data
```

如果安装在别处，在 `.env` 设置：

```bash
IFIND_MCP_SKILL_DIR=/absolute/path/to/ifind-finance-data
```

网页右上角有显式的「iFinD 设置」按钮，可查看配置状态并直接更换 API Key。设置接口只允许本机访问，新 Key 不回显、不写入浏览器存储或项目目录；保存到本机 Skill 的 `config/mcp_config.json` 后，下一次工具调用立即生效，无需重启网页服务。

> 不要把个人 iFinD API Key 写入 `vendor/`、README 或 Git。其他人下载项目后应各自在「iFinD 设置」中填写自己的 Key。

### 4.1 Agent 与 MCP 工具

网页顶部「金融研究 Agent」提供自然语言研究入口。运行路径：

```text
用户问题
→ 模型选择工具
→ 同花顺 MCP
→ 标准化数据与确定性计算
→ 模型基于结果回答
→ 需要时生成同行比较报告
```

MCP 当前提供 38 个只读工具，覆盖：

- A 股选股、财务、行情、股东、事件、风险和 ESG；
- 港股和美股；
- 基金、债券、指数板块、期货；
- 公告、新闻和热点事件语义搜索；
- 宏观及行业 EDB 数据。

每个问题最多执行 8 次工具调用。完整工具结果保存到
`output/agent_sessions/<session-id>/raw/`，模型只接收摘要，避免上下文过载。

同行业务能力分为六个 Skill：

1. `resolve_peer_set`：确认目标与候选可比公司；
2. `fetch_peer_dataset`：批量获取并标准化 MCP 数据；
3. `build_peer_tables`：生成估值、经营、可比范围和数据质量表；
4. `build_peer_charts`：生成估值柱状图、增长利润率图和增长估值气泡图；
5. `analyze_peer_structure`：生成固定七段行业架构分析；
6. `run_peer_analysis`：一次完成取数、计算、制表、作图和固定报告；
7. `export_peer_report`：按数据集导出 Word/PDF。

用户明确要求“同行分析”或“可比公司报告”时，Agent 直接返回
`run_peer_analysis` 的固定报告，不再另写一套替代结构。只要求表格或架构分析时，
可以分别调用 `build_peer_tables` 和 `analyze_peer_structure`。
只要求图表时调用 `build_peer_charts`，返回 SVG、Markdown 图片引用和数据。

聊天回答由服务端安全渲染 Markdown，因此表格会显示为 HTML 表格；原始 Markdown
仍保留用于复制和导出。会话右侧同时提供报告预览和文件下载。

Agent 聊天框支持在提问时同时添加多个文件。附件保存到
`output/agent_sessions/<session-id>/uploads/`，然后复用 `documents.read_documents()`：
先用本地代码解析；解析失败、乱码、扫描件或水印文字才会进入内网 PaddleOCR-VL 兜底。
解析结果作为本轮问题上下文交给 Agent，附件名称、类型、字符数和解析说明会随消息显示。

### 4.2 口径：TTM 与时点值

- 利润表使用 TTM：`本期累计 + 上年全年 − 上年同期累计`；
- 资产负债表使用最新报告期时点值；
- 市值使用交易日价格 × 交易日股本；
- 汇率来自 MCP EDB，取不到可靠汇率时不生成跨币种倍数；
- TTM、EV 和估值倍数由 `finance_math.py` 计算，不交给模型做算术。

报告期由 `latest_report_period()` 按法定披露截止日选择。没有数据或字段无法解析时
保留为空并说明原因，不通过模型记忆补全。

### 4.3 调试与测试

离线测试：

```bash
.venv/bin/python -m unittest discover -s tests -t . -v
node tests/test_agent_ui.mjs
```

真实 MCP 冒烟测试会消耗少量 MCP 请求额度：

```text
.venv/bin/python tests/agent_live_smoke.py
```

### 4.4 金融业的 EV 倍数排除规则

银行、券商、保险的资产负债表与工商企业不可比：负债端主要是客户存款、客户保证金、
卖出回购与同业拆借，资产端有大量客户资金与自营金融资产——这些是它们的**经营标的**，
不是为经营资产融资借来的钱。于是 `EV = 市值 + 债务 − 现金` 这个式子在它们身上失去
业务含义，算出来的 EV/Revenue 看着再低也不能横向比（本组中信证券就是活例子）。

规则（`models.classify_financial` + `metrics.median_by_group`）：

- **分类依据优先用行业标签**，使用 MCP 公司资料返回的行业分类（如 非银金融 / 银行），
  缺失时才退回公司名关键字。
  **有标签时绝不用关键词推翻它**——否则「财富趋势」（做证券行情交易软件，行业=计算机）
  会因为业务描述里有"证券"被误伤成券商。
- **任何 `ev_` 前缀的指标都排除金融企业**（不只是 EV/Revenue、EV/Gross Profit；
  以后加 EV/EBITDA、EV/FCF 会自动纳入，不用改代码）。
- **不删数据**：被排除公司的市值、EV、PE/PB、收入、利润率照常保留并展示，
  EV 倍数在表里带 `†` 标记，供审计追溯。
- **不把缺失/不适用当 0**：`median_of` 先滤掉 `None`，被排除的公司直接不进样本。
- **Rule of 40、PE、PB 不受影响**——它们不含 EV，金融企业照常参与统计。
  报告会写清这两类指标的样本量不同（EV 倍数 4 家 vs Rule of 40 6 家）。

报告里新增「估值口径说明」一节，内容全部从实际计算结果生成：点名列出被排除的公司与
子行业、解释结构差异、给出 PE/PB 的样本量与中位数及缺失原因。

**已知覆盖缺口**：部分小市值或新上市标的可能没有完整行业字段；没有任何行业依据时
不作金融判定，宁可不排除也不误伤。

> **一个已实测的口径坑**：MCP 返回的 PE / PB 与
> "市值 ÷ 我们自己算的 TTM 归母"**对不上**——同一交易日它给 PE=82.4，而
> 1502 亿市值 ÷ 36.56 亿 TTM 归母 = 41.1，正好差 2 倍，说明它用的是另一套口径
> （大概率扣非归母或不同年化方式）。所以报告里不要把它和我们自算的倍数混在一张表里。
> 另外实测总股本会因送转变化，算市值必须取**交易日当天**的股本，不能拿报告期的。

> 注意：MCP 未返回的字段会保持为空，对应市值/EV 可能显示 n/a。

## 五、输出示例

默认输出与参考报告同源同口径：核心可比组（SNOW/MDB/ESTC/TDC）中位数
EV/Revenue 7.4x、EV/GP 10.0x，全组中位数（含 PLTR）EV/Revenue 21.9x；SNOW 自身
EV/Revenue 21.9x、EV/GP 32.6x、Rule of 40 50.4。

> 口径说明：本 agent 的数字是「从原始输入一次性重算」得到的。原始参考报告在
> 市值、EV、营收、毛利率等字段各自做了多次四舍五入，因此少数推导倍数可能与手写
> 报告有 ±0.1 的尾差（例如 MDB EV/Revenue 9.9x vs 9.8x）。这正是「计算引擎可审计、
> 可复现」的代价，也便于换成真实数据源后自动重算。

> 免责声明：本 agent 生成内容基于公开数据与量化分析，仅供参考，不构成投资建议。
