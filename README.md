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
| 扫描件 / 图片 OCR 兜底 | 本地抽不出可用文字时，把原始 PDF/图片交给内网 Windows 上的 PP-StructureV3 服务重试；知识库入库与同行比较的材料读取共用同一套 | `ocr.py` + `documents.py`（见 3.5） |
| 需求解析 | 从一句话里抽出目标公司 / 可比组 / 赛道 / 关注指标（LLM + 规则兜底） | `plan.py` |
| 可比公司选择 | 按解析结果分层：核心 / 邻近 / 未上市锚点，并给出数据来源 | `live_data.py` |
| 金融数据采集 | 市值、EV、收入、毛利、增速、利润率 | `DataSource` 协议；美股 SEC/Nasdaq，A股 同花顺 iFinD（`ifind.py`）/ 腾讯自选股（`westock.py`），其余搜索 + 模型 |
| 宏观 / 选股 / 公告（同花顺） | EDB 宏观、问财语义选股、板块成分、公告 | `ifind.py`（9 个 `ifind_*` 工具，见第四节 4.1） |
| 口径对齐 | LTM 跨财年归一、GAAP/Non-GAAP 区分、剔除退市标的 | `data.py` / `report.py` |
| 估值计算 | EV/Revenue、EV/GP、Rule of 40、增长调整倍数、中位数 | `metrics.py` |
| 情景估值 | 隐含 EV / 每股价值 / 相对现价 | `metrics.scenario_implied_values` |
| 可视化 | 倍数对比图、Rule of 40 拆解图、增长-估值气泡图 | `charts.py`（纯 SVG，零依赖） |
| 报告撰写 | 结构化中文投行风格报告 + 来源与免责声明 | `report.py` |
| 公司动态 / 行业数据 | 报告内含「近期公告 + 卖方研报评级」与「行业经营数据（价格/产量/销量）」两节 | `report.py` + `westock.py` 数据工具 |
| 语言/推理（可选） | 结论摘要、分析性文字、综合判断的生成 | `llm.py`（有 `DEEPSEEK_API_KEY` 时启用） |
| 交互界面 | 本地网页控制台：输入需求 → 实时日志 → 报告 + 图表在线预览 → 导出 Markdown / PDF | `gui.py` + `comps_agent/webui/index.html` |

## 二、架构

```
prompt ──► [可选 LLM 解析] ──► DataSource ──► metrics 计算 ──► charts(SVG) ──► report.md
                                   │
                                   ├── 浏览器 GUI（本地 http.server + 任务线程 + 内联 SVG）
                                   └── 生产环境替换为行情/财报 API 适配器
```

- `agent.py`：编排入口（CLI）。
- `comps_agent/documents.py`：目标公司材料的收集与解读（纯标准库解析 PDF / Word / Excel / PPT / 文本，交给模型抽取结构化信息）。
- `comps_agent/data.py`：数据源接口 + 离线样例数据（复现参考报告的数字）。
- `comps_agent/plan.py`：需求 → 分析计划（目标公司、可比组、赛道、关注指标）。
- `comps_agent/live_data.py`：按计划取数：SEC XBRL / Nasdaq 行情 / 搜索 + 模型抽取，并标注每行的数据来源。
- `comps_agent/metrics.py`：纯函数估值计算，结果可审计。
- `comps_agent/charts.py`：零依赖 SVG 图表。
- `comps_agent/report.py`：确定性报告生成。
- `comps_agent/llm.py`：可选 DeepSeek 叙事层（OpenAI 兼容接口，标准库 `urllib`，无硬依赖）。
- `comps_agent/gui.py`：本地网页 GUI（标准库 `http.server`，后台线程跑任务，`/api/*` 接口）。
- `comps_agent/webui/index.html`：单文件前端（内联 CSS/JS，无 CDN）。
- `comps_agent/mdrender.py`：极简 Markdown→HTML 渲染器（GUI 用，零依赖）。

## 三、运行

> **输入驱动**：agent 会先把你的需求解析成「目标公司 + 可比组」的计划，再按这个计划取数。
> 目标公司完全由你的输入决定——不会出现「问 A 公司、答 B 公司」的情况；无法覆盖的字段会
> 在报告里标成 n/a 并注明原因，而不是悄悄换一份现成报告。

零第三方依赖，Python 3.9+ 即可：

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

- **两个模块可切换**：顶栏「**同行比较** / **知识库问答**」两个 Tab。前者是下面的可比公司分析流程；
  后者是企业知识库页面——上传文件入库 + 直接提问，AI 依据知识库内容回答并逐条给出引用（详见 3.4）。
- **一句话输入**：左侧填需求，目标公司/赛道由你指定（预设提示词是通用模板，把 `【】` 换成你的目标即可）。
- **目标公司材料（新）**：把目标公司发来的公司介绍 / 业务说明 / 财务摘要等文件拖进左侧「目标公司材料」区域（支持 PDF / Word / Excel / PPT / 文本 / Markdown / HTML）。模型会**先解读这些材料**：抽出目标公司信息，并把材料里提到的**同行业其他公司**自动纳入可比组候选；报告里会单列出「目标公司提供材料解读」一节，逐条标注来自哪个文件。也可以只传材料、不写需求。
- **解析可见**：运行后报告上方会显示「本次解析」（目标公司 / 赛道 / 可比组 / 解析方式），可核对 agent 是否理解对了。
- **实时日志**：抓数 → 计算 → 画图 → 写报告的每一步都带时间戳显示，长任务不会「假死」。
- **报告在线预览**：Markdown 报告渲染成网页，三张 SVG 图**内联**在正文中；自动生成目录，表格分组分层高亮。
- **导出**：复制 Markdown / 下载 `.md` / 打开输出目录 / 打印或另存 PDF。
- **运行历史**：本次会话的每次运行都列在左侧，点一下即可切换查看；刷新页面时地址栏里的 `?job=<id>` 会恢复同一份报告。

> **关于泛化**：GUI 不绑定任何公司或行业——占位提示词、预设模板、报告渲染都是目标无关的。
> 「实时联网数据」（默认）会先解析你的需求，再按目标公司取数；拿不到权威数据（非美股、未上市）
> 的公司会走搜索 + 模型抽取，并在报告里标注来源与缺口。若只想离线看报告样式，可勾选
> **「演示模式（忽略输入）」**——它会输出一份固定的内置样例报告，页面上会有明显提示。

常用参数：

```bash
python gui.py --port 8800        # 换端口（0 = 随机空闲端口）
python gui.py --no-browser       # 不自动开浏览器
python gui.py --out output/gui   # 每次运行的输出目录（默认 output/gui/<时间戳>）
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

**换一台电脑部署（比如换成自己的笔记本）**需要带上：

1. **整个项目文件夹**，包括 `.env`（里面是 DeepSeek key，别外传；共享演示建议单独申请一个 key）；
2. 该机器上有 **Python 3.9+**（Windows 安装时记得勾选 *Add python.exe to PATH*）；
3. 可选：`westock` CLI（A 股数据源）。没有也能跑，只是 A 股会退回「搜索 + 模型抽取」。
   重建方式：安装 `westock-data` 技能后执行其 `scripts/setup.sh`；
4. 不需要拷 `.cache/` 和 `output/`，程序会自动生成。

长期挂在办公室机器上：

```bash
nohup python gui.py --lan --token 你的口令 > /tmp/comps-gui.log 2>&1 &
caffeinate -i &     # macOS：防止跑任务时机器休眠（可选）
```

几个使用约定：

- **访问口令**：不设 `--token` 时局域网内任何人都能打开并发起任务（会消耗你的 API key），
  所以终端会打印一条 ⚠️ 提醒。口令只防误入，不是加密，别把它当安全边界。
- **任务归属**：每个人只看到自己提交的记录（历史列表默认「只看我的」，可勾「看全部」）；
  报告链接是共享的，同事之间可以直接互发。
- **「打开输出目录」按钮**：只在服务器本机显示，远程同事看不到（否则会去开别人电脑的文件夹）。
- **并发**：服务是多线程的，几个人同时跑没问题；但每次都调用 DeepSeek，人多时请错峰，
  或提醒大家用「演示模式」先看报告样式。
- **同时使用时的排队**：默认**最多同时跑 3 个任务**，多出来的自动排队（界面右上角显示
  `并发 x/3 · 排队 n`，排队中的任务会写明「前面还有任务在跑」）。用 `--max-concurrent N`
  调整；人多建议设 2。每个任务在独立线程里跑，互不干扰，任务列表按浏览器会话隔离（默认只看自己的）。
  被 DeepSeek 限流时叙述层会自动重试，仍失败则回退到确定性底稿，不会让整份报告失败。
- **只是打开网页不算占用**：不点「生成报告」就不占并发名额、不调用模型、不写任何文件，
  每个空闲标签页只占一条连接（约 60KB 内存）和每 30 秒一次 728 字节的负载查询
  （标签页切到后台时自动降到 60 秒一次）。真正占用从点下「生成报告」开始。
- **防火墙**：首次启动 macOS 会弹「是否允许 Python 接受传入网络连接」，选**允许**；
  没弹出但同事连不上时，去 系统设置 → 网络 → 防火墙 里放行。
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
> 报告里会标注「未读取」并提示换文字版）。旧版 `.doc` 二进制格式不支持，请另存为 `.docx` 或 PDF。
> 没配 `DEEPSEEK_API_KEY` 时，材料只做原文摘录、不做结构化抽取。

想复现内置的云数据平台样例报告（离线、与输入无关）：

```bash
python agent.py --demo --out output
```

可选启用 DeepSeek 生成「结论摘要 / 分析性文字 / 综合判断」（数字与表格仍由代码计算）：

```bash
export DEEPSEEK_API_KEY=sk-xxxx
python agent.py "..." --llm
```

可选环境变量：

| 变量 | 说明 | 默认值 |
|---|---|---|
| `DEEPSEEK_API_KEY` | 必填 | — |
| `DEEPSEEK_BASE_URL` | OpenAI 兼容接口地址 | `https://api.deepseek.com` |
| `DEEPSEEK_MODEL` | 模型名（`deepseek-flash` = DeepSeek-V4.1-Flash，`deepseek-v4-pro` = V4-Pro） | `deepseek-flash` |

> `--llm` 只是把「确定性底稿」交给模型重写分析性/总结性文字；所有表格、倍数、百分比、
> 情景表、图与免责声明都会要求模型逐字保留，避免数字漂移。未配置 key 时 `--llm` 会自动
> 退回确定性模板。

### 3.4 本地知识库（BM25 + 向量混合检索）

知识库工具把内部资料索引到本地 SQLite（`kb/index.db`），检索走「关键词（FTS5 + BM25）+
本地向量（sentence-transformers）」两路召回，再用 RRF（倒数排名融合）合并。**向量在本机
计算，文档正文、查询、向量都不出网**。

```bash
# 1) 项目自己的虚拟环境（Python 3.12；不要装进系统 Python / bundled runtime）
uv venv --python /Users/cole/.local/bin/python3.12 .venv
uv pip install --python .venv/bin/python numpy torch sentence-transformers huggingface_hub pypdf pdfminer.six

# 2) 一次性下载公开模型权重（唯一需要联网的步骤，约 92MB）
.venv/bin/python -m comps_agent.embedding download

# 3) 入库 + 检索（也可直接调用 agent 工具 kb_index / kb_search）
.venv/bin/python -m comps_agent.kb --index ./我的资料 --project 投后 --status
.venv/bin/python -m comps_agent.kb --rebuild-vectors        # 只补缺失/过期的向量
.venv/bin/python -m comps_agent.kb --rebuild-vectors --force # 换模型后全部重算
.venv/bin/python -c "from comps_agent import kb; print(kb.search('回款变慢', top_k=3))"
```

模型文件默认在 `models/bge-small-zh-v1.5/`（`BAAI/bge-small-zh-v1.5`，512 维，约 92MB）。
加载时强制 `local_files_only` + `HF_HUB_OFFLINE=1` + 关闭 `trust_remote_code`，因此**推理阶段
完全离线**；模型缺失时 `kb_search` 会返回可读提示而不是伪造结果。

工具（均标记 `internal`，调用写审计 `output/tool_calls.jsonl`，含调用者、检索模式、命中文件）：

| 工具 | 用途 |
|---|---|
| `kb_index` | 入库/增量更新（哈希增量；未变的块复用已有向量），可带 `level` / `project` |
| `kb_search` | 统一检索入口：`retrieval=auto/hybrid/bm25/vector`，支持 `level`/`project`/`kind` 过滤 |
| `kb_vector` | 向量索引 `status` / `rebuild`（只动向量，不动原文与关键词索引） |

配置集中在 `.env` / 环境变量（完整清单见 `.env.example`）：`KB_VECTOR_ENABLED`、
`KB_EMBEDDING_MODEL`、`KB_EMBEDDING_LOCAL_PATH`、`KB_EMBEDDING_BATCH_SIZE`、
`KB_VECTOR_TOP_K`、`KB_BM25_TOP_K`、`KB_RRF_K`、`KB_VECTOR_FALLBACK_TO_BM25` 等。
其中 `KB_RRF_BM25_OR_WEIGHT`（默认 0.5）控制"关键词没有精确命中、放宽匹配(OR)时"那一路的权重：
放宽匹配的名次本身不可信，降权可避免无关段落被排到引用第一条（实测见 KB_DESIGN 9.7）。

**关掉向量检索**：`KB_VECTOR_ENABLED=0` —— BM25 路径保持不变，`kb_search` 会在结果里
注明实际用的是哪种检索模式。

**故障排查**：

| 现象 | 处理 |
|---|---|
| `kb_search` 结果里 `retrieval: bm25` + 警告「未安装本地向量依赖」 | 按上面第 1 步在 `.venv` 里装依赖，并用 `.venv/bin/python` 运行 |
| 警告「本地模型目录不存在」 | 执行 `.venv/bin/python -m comps_agent.embedding download` |
| 警告「向量索引不完整 / 覆盖 xx%」 | `.venv/bin/python -m comps_agent.kb --rebuild-vectors`（失败可安全重试） |
| `kb_vector status` 显示 `reason: 向量索引与当前模型/配置不一致` | 换过模型：`--rebuild-vectors --force`（旧向量会被清除，不会与新向量混用） |
| 第一次检索明显变慢 | 首次调用要加载模型（本机实测冷启动约 2s，含 import torch）；进程内只加载一次 |
| 依赖装不上（网络受限） | 先在能联网的环境下载 wheel / 模型目录，再拷进内网；运行期不需要网络 |
| **引用出来的原文是乱码** | 见下面「解析质量」一节：装 pypdf 后重新入库即可 |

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
| 知识库状态 | 文档数 / 文本块数、向量就绪与覆盖率、模型与本地路径；`刷新` / `重建向量索引` / `强制全量重建` |
| 上传文件进知识库 | 拖拽或选择文件（PDF / Word / Excel / PPT / 文本 / Markdown / CSV / HTML），选项目与密级后「入库 / 更新知识库」；同名文件再次上传视为更新，入库过程与向量统计会打印在下方日志 |
| 已入库文件 | 列出库里每个文件（类型 / 密级），网页上传的文件右侧有 `×` 可删除（删除会同步清理索引，原内容立刻检索不到） |
| AI 问答框 | 输入问题（⌘/Ctrl + Enter 发送）→ 服务器先用 BM25 + 向量检索，再把命中的片段交给模型组织回答，逐条标注 `[1][2]` 引用；每条引用都带来源文件、章节、原文片段、关键词排名 / 向量排名 / 融合分，可点开核对 |

问答区的几个开关与提示：

- **用模型生成结论**：勾上 = 模型基于检索结果写结论；不勾 = 只返回检索到的原文片段（不生成结论）。
  没配 `DEEPSEEK_API_KEY` 时会自动退化成「只给原文片段」。
- **项目 / 密级 / 检索模式 / 条数**：过滤与检索方式和命令行一致（`自动 / 混合 / 仅关键词 / 仅向量`）。
- **「条数」是召回数量，不是答案条数**：它决定每次从库里取多少片段（3/5/8）交给模型、并显示成引用卡片。
  检索总是取"最接近的 N 条"，**资料里没有相关内容时也会返回 N 条**，所以要看清每张引用卡片上的标记：
  `已被回答引用` = 模型确实用它作为依据；`仅召回·未使用` = 只是这次检索里比较接近的候选，不是答案依据。
  一条都没被引用，基本可以判定知识库里没有能回答这个问题的内容。
- **数据边界提示条**：如果模型端点是公网地址，页面会明确提示「检索到的知识库正文会随问题一起发往该端点」；
  设置 `KB_BLOCK_INTERNAL_EGRESS=1` 后，问答只返回原文片段、不把正文发出去（页面会显示拦截原因）。
- **回答卡片底部**会写清本次实际用了哪种检索模式（混合 / 仅关键词 / 仅向量）、命中块数、向量覆盖率，
  以及「模型结论」还是「未用模型：仅原文片段」——不会假装用了模型。

### 3.5 扫描件 / 图片：内网 OCR 兜底

本地解析拿不下的时候（扫描件没有文字层、PDF 子集字体抽出乱码、只有水印的电子签章件），
可以把**原始字节**交给一台 Windows 机器上跑的 PP-StructureV3 服务再做一次 OCR。
两条链路共用这一套，不需要分别配置：

- **知识库入库**（`kb_index`）：扫描件 PDF 在入库前会走 OCR，结果同样过一遍可读性体检；
- **同行比较的目标公司材料**（`read_document`）：PDF 和**图片**（png/jpg/tif/bmp/webp）
  都能读，OCR 来源与耗时写进报告「目标公司提供材料解读」表的**备注列**
  （`OCR 兜底（pp-structure-v3，N 页，…）`）。

**触发条件是"本地失手"，不是"所有文件都发"**：本地能正常抽出可用文字的文件绝不会调用
远程服务，不会白白占用那台机器的 GPU。OCR 回来的文本还要过同一道质量闸，不合格就退回
"解析失败"，不会把半成品塞进索引或喂给模型。

Windows 侧的安装、引擎选型（GPU / CPU 兜底）、显存要求与自检脚本见
[`windows_ocr/README.md`](./windows_ocr/README.md)。Mac 侧只按下面几项配 `.env`：

```bash
# 不配 COMPS_OCR_URL 就完全关闭，行为与没有它时完全一致
COMPS_OCR_URL=http://ocr-win:8766     # Tailscale MagicDNS 名或 100.x 地址
COMPS_OCR_TOKEN=                      # 与服务端启动时的口令保持一致
COMPS_OCR_DPI=200                     # 扫描件渲染 DPI，6GB 显存下 200 就够，别往上加
COMPS_OCR_MAX_PAGES=50                # 单文件页数上限
COMPS_OCR_TIMEOUT=720                 # 不设则按页数上限自动缩放
COMPS_OCR_CACHE=                      # 默认 <仓库>/.cache/ocr
COMPS_OCR_ALLOW_PUBLIC=0              # 1 = 允许发往公网端点（默认只允许内网 / 组网地址）
```

几个容易踩的点：

- **服务在不在线不影响主流程。** 不可达时行为与没有 OCR 时一致（本地该怎么失败就怎么失败，
  并给出可操作的原因）。设计上还特意避免了一件事：`ocr.signature()` 把"服务不可达"当成
  暂时状态、沿用上次记录的引擎标识——否则 Windows 一关机，知识库就会把靠 OCR 才入库的文件
  全部重解析一遍，而那些文件又会因为服务不可达而写回 0 块，内容就丢了。
- **同一份文件不会重复打 OCR。** 结果按「文件哈希 + DPI + 页数上限」缓存，命中还要求引擎
  指纹一致，所以引擎升级后旧结果自动失效。
- **数据边界。** 默认只允许发往内网 / Tailscale 组网地址（`100.64.0.0/10` 也算内网），
  要发往公网端点必须显式设 `COMPS_OCR_ALLOW_PUBLIC=1`。

> 已知缺口：`kb_index` 目前只收 `docx/xlsx/pptx/pdf/txt/md/csv/tsv/json/html`，
> **图片文件不进知识库**（`.png/.jpg` 不在 `kb.SUPPORTED_EXTS` 里），图片只有走同行比较的
> `read_document` 才读得到。OCR 层本身已经支持图片，要让图片也能入库，把扩展名加进
> `kb.SUPPORTED_EXTS` 即可。

## 四、接入真实数据

联网取数由 `PlannedDataSource`（`comps_agent/live_data.py`）完成，按解析出的目标公司/可比组抓取：

- 基本面（收入/毛利/增速/股本/净债务）：SEC EDGAR XBRL（`web.sec_fundamentals`）
- 实时股价：Nasdaq 免费行情接口（`web.nasdaq_price`）
- **A 股基本面与行情（主）：同花顺 iFinD**（`comps_agent/ifind.py`，走 HTTP 接口）——TTM 营收、
  毛利、营业利润(TTM)、净债务、总股本与收盘价，换算成美元十亿后与美股同表。取数失败或未覆盖时
  自动退回腾讯自选股，来源标签逐行写明走的是哪条链路
- **A 股基本面与行情（备选）：腾讯自选股**（`comps_agent/westock.py` 调用 `westock` CLI）
  ——营收 TTM、毛利率、单季增速、有息负债/现金、注册资本与股价；人民币按**实时汇率**
  （`westock kline fxUSDCNY`，如 2026-10-09 为 1 美元=6.6971 元）折算成美元口径，汇率查不到时
  回退默认值并在来源标签里注明
- 搜索：DuckDuckGo HTML（`web.search`）
- Non-GAAP 营业利润率：公司 8-K 财报稿（EX-99.1）+ 模型抽取，未覆盖时用搜索兜底
- 非美股 / 未上市公司画像、私有与并购锚点：搜索 + 模型抽取

```bash
python agent.py "帮我做 Snowflake (SNOW) 的同行分析，可比公司包括 MongoDB (MDB)、Elastic (ESTC)" --out output_live
```

> GUI 里默认就是这条路径（「实时联网数据」默认勾选）。每一行数据在报告里都会标注来源：
> `SEC XBRL + Nasdaq 行情（权威口径）` / `搜索 + 模型抽取（二手口径，需核对）` / `未找到公开数据`，
> 缺失字段也会在「数据来源与缺口」表里逐项列出。

> **腾讯自选股（A 股数据源）为可选依赖**：安装
> [`@tencent-adm/westock-data`](https://skillhub.cn) 技能（含 `westock` CLI）后，
> A 股可比公司会自动走这条权威链路并把来源标注为 `腾讯自选股 westock`；
> 未安装时自动回退到「搜索 + 模型抽取」，功能不受影响，只是 A 股精度会下降。
> 安装后若 `westock` 不在 PATH，`comps_agent/westock.py` 会尝试 `~/.local/bin/westock`。

### 4.1 同花顺 iFinD 数据接口

官方「数据接口」有两条路，**这里只能走 HTTP**：SDK 依赖本地二进制，官方 pip 包
（`iFinDAPI`）只带 `Linux/bin64/*.so` 与 `Windows/bin/x64/*.dll`，没有 macOS 版本，
而 `iFinDPy.py` 全程用 ctypes 加载它们。HTTP 接口无需初始化，只需一个 `refresh_token`。

配置（写进 `.env`，`IFIND_*` 由 `llm._load_dotenv` 统一加载）：

```bash
# 获取方式：Windows 版超级命令客户端「工具 → refresh_token 查询」，
# 或网页版超级命令 → 账号详情（https://quantapi.10jqka.com.cn/gwstatic/static/ds_web/super-command-web/index.html）
# 账号续期或权限变更后必须重取；重取后所有环境旧的 token 全部失效。
IFIND_REFRESH_TOKEN=
IFIND_BASE_URL=https://quantapi.51ifind.com   # 可选
IFIND_CACHE_TTL=3600                          # 幂等接口缓存秒数，0 = 关闭
```

`access_token` 有效期 7 天，`ifind.py` 自动换取、缓存到 `output/.ifind_token.json`，
401 时自动续期并重试一次；单个 token 最多绑 20 个 IP（报 `Device exceed limit` 时刷新可重置绑定）。
公司网络若限制出网，需放行 `quantapi.51ifind.com:443`（备用域名 `ft.10jqka.com.cn`）或配置代理。

已注册 9 个工具（`python -m comps_agent.tools` 可查）：`ifind_fundamentals`（A股财务估值快照）、
`ifind_basic_data`（任意指标）、`ifind_series`（日期序列）、`ifind_quotes`（历史行情）、
`ifind_realtime`（实时行情/日内快照）、`ifind_edb`（宏观，补上路线图缺的宏观数据工具）、
`ifind_wencai`（问财语义选股，给可比组做外部校验）、`ifind_block`（板块成分）、
`ifind_notices`（公告，与 `cn_notices` 互为双源）。

> **配额**：真实额度看超级命令「账号详情」。实测这个正式版账号：
> 行情数据 1.5 亿条、基本面数据 500 万条、EDB 500 万条、公告查询 100 万次、
> 智能选股 1.5 万次、公告下载 100 次。
>
> **不同类别计法不同**：行情（实时/高频/历史/快照）与基本面（基础数据/日期序列/专题报表）
> 按**条**计，`ifind_block` 取全部 A 股一次就是 10776 条；而**智能选股按"次"计**
> （实测调 5 次记 5 次，与单次返回 1073 只股票无关）。示例文档说问财"不消耗流量"，
> 指的是不占行情/基本面额度，但它有自己的次数配额，别当免费接口刷。
>
> `ifind.usage()` 按端点累计本进程的 `dataVol`，仅供自查，**不是官方额度口径**；
> 官方额度查询 `THS_DataStatistics` 手册里只有 SDK 版本、没有 HTTP 端点，只能看网页。

真实联调（需要联网 + 有效 token，会消耗配额，不参与 `unittest discover`）：

```bash
.venv/bin/python tests/ifind_live_smoke.py    # 9 个工具逐个打通，并打印本次配额消耗
```

### 4.2 口径：流量项 TTM、存量项时点值

同一套接口里，三类字段的正确读法完全不同，混用会直接把估值倍数算错：

| 口径 | 包含 | 取法 | 参数形态（实测） |
|---|---|---|---|
| `flow` | 利润表 / 现金流量表：收入、毛利、归母净利润、EBITDA | **TTM 滚动 12 个月** | 报告期，如 `20240930` |
| `stock` | 资产负债表：总资产、负债、货币资金、短期借款、应付债券 | **最新报告期时点值** | `报告期,1`（1=合并口径） |
| `market` | 市盈率、市净率、总股本、收盘价 | **交易日当天** | `交易日,100,交易日` |

**为什么利润表必须做 TTM**：A 股定期报告披露的是**年初至今累计值**——三季报是 9 个月、
一季报是 3 个月，直接拿去当估值分母会少算一个季度。`ifind.ttm()` 的算法是
`TTM = 本期累计 + 上年全年 − 上年同期累计`（报告期是年末时自动退化成"本年全年"）。
实测 300033.SZ：H1'26 26.46 亿 + FY'25 60.29 亿 − H1'25 17.79 亿 = **68.95 亿**。

**为什么资产负债表不能做 TTM**：现金、债务本来就是时点存量，做 12 个月滚动没有业务含义；
而且它们是**净债务/EV 的减项**，用错期间会和分子（市值，时点数）错配。

**报告期怎么选**：不能用"上一个已结束的季末"。10 月 13 日时 9 月末刚过、三季报还没披露，
会取回一串 null。`latest_report_period()` 按法定披露截止日判断（一季报 4/30、中报 8/31、
三季报 10/31、年报次年 4/30），取最后一个已到期的报告期。

**指标 ID 从哪来**：手册没有全量列表，猜名字的命中率很低（猜错返回 `-4210`）。
权威来源是超级命令 →「基础函数」→ 指标选择里的搜索框，选中后会显示指标代码和参数提示。
已确认的清单：

| 口径 | 名称 | 指标代码 | 参数 |
|---|---|---|---|
| flow | 营业收入 | `ths_revenue_stock` | 报告期 |
| flow | 毛利 | `ths_gross_profit_stock` | 报告期 |
| flow | 归母净利润 | `ths_np_atoopc_stock` | 报告期 |
| flow | EBITDA | `ths_ebitda_stock` | 报告期 |
| flow | 营业收入(TTM) / 营业利润(TTM) | `ths_or_ttm_stock` / `ths_op_ttm_stock` | 交易日,100 |
| stock | 资产总计 / 负债合计 / 货币资金 | `ths_total_assets_stock` / `ths_total_liab_stock` / `ths_currency_fund_stock` | 报告期,1 |
| stock | 带息债务 / 净债务 / 股东权益(MRQ) | `ths_interest_bearing_debt_stock` / `ths_net_debt_stock` / `ths_holder_equity_mrq_stock` | 报告期,1 |
| market | 市盈率 / 市净率 / 总股本 / 收盘价 | `ths_pe_stock` / `ths_pb_stock` / `ths_total_shares_stock` / `ths_close_price_stock` | 交易日,100,交易日 |

> 目录给衍生指标（带息债务/净债务）的参数提示是 `8`（自动取最新报告期）。
> 实测 `报告期,1` 同样有效，代码里统一用后者——结果不会随"今天"漂移。

**自算 TTM 有独立交叉校验**：同花顺自带 `ths_or_ttm_stock`，实测与自算值
**相对差异 0.0000%**（2025-10-13：都是 51.1294 亿），说明"本期累计 + 上年全年 −
上年同期累计"与它的口径一致。`ttm_check` 会把两者逐行比对，差异 >0.5% 时标 `mismatch`。

另一组实测一致性佐证：`净债务 −124.49 亿 = 带息债务 0 − 货币资金 124.49 亿`；
`股东权益(MRQ) 76.73 亿 = 总资产 143.08 − 负债 66.36 亿`。

**接进流水线时的四个口径细节**（都在 `ifind.to_metrics()` 里）：

1. **营收分母用「营业总收入」而不是「营业收入」**。实测东方财富 TTM 营业收入只有 42.34 亿、
   营业总收入 197.17 亿——券商/金融平台的利息净收入与投资收益计入营业总收入但不计入营业收入。
   用错行会算出**营业利润率 403%**（比"收入"还大的利润）；换成营业总收入是 86.57%。
   其余四家（同花顺/中信证券/科大讯飞/中国平安）两种口径数值完全相同，换过来没有副作用。
2. **单季同比要先还原单季**。报告里的"增速"是**最新单季 YoY**，而披露值是年初至今累计，
   所以要先做 `本期累计 − 上一季累计`，再和去年同季比；直接拿累计值比出来的是"年初至今同比"。
3. **净债务缺失时用 `带息债务 − 货币资金` 兜底**，并标 `net_debt_derived=True`。
   这个等式在东方财富（4013.62−1537.32=2476.30 vs 同花顺给的 2476.29）和
   同花顺（0−124.49=−124.49）上都精确成立；中信证券这类同花顺不给净债务的标的就是靠它补齐 EV。
4. **比率越界就置空并标 `suspect`**。营业利润率超过 ±150% 在正常报表里不可能出现，
   遇到就说明口径错配（而不是"公司特殊"），此时宁可留空并在来源标签里写"需复核"。

### 4.3 金融业的 EV 倍数排除规则

银行、券商、保险的资产负债表与工商企业不可比：负债端主要是客户存款、客户保证金、
卖出回购与同业拆借，资产端有大量客户资金与自营金融资产——这些是它们的**经营标的**，
不是为经营资产融资借来的钱。于是 `EV = 市值 + 债务 − 现金` 这个式子在它们身上失去
业务含义，算出来的 EV/Revenue 看着再低也不能横向比（本组中信证券就是活例子）。

规则（`models.classify_financial` + `metrics.median_by_group`）：

- **分类依据优先用行业标签**，复用项目已有的 28 个行业命名（`westock` 的
  `profile.industry`，如 非银金融 / 银行），缺失时才退回公司名关键字。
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

**已知覆盖缺口**：行业标签只在 `westock` 装了、或同花顺链路能顺带取到时有值
（本次案例 6/7 家）；没有任何行业依据时不作金融判定，宁可不排除也不误伤。
美股走 SEC 链路时没有行业标签，只有公司名带「银行/证券/保险」字样才会被识别。

> **一个已实测的口径坑**：同花顺自带的 `ths_pe_stock` / `ths_pb_stock` 与
> "市值 ÷ 我们自己算的 TTM 归母"**对不上**——同一交易日它给 PE=82.4，而
> 1502 亿市值 ÷ 36.56 亿 TTM 归母 = 41.1，正好差 2 倍，说明它用的是另一套口径
> （大概率扣非归母或不同年化方式）。所以报告里不要把它和我们自算的倍数混在一张表里。
> 另外 `ths_total_shares_stock` 实测从 5.376 亿股（2025-01-13）变成 7.5264 亿股
> （2026-10-12，期间 10 送 4），算市值必须取**交易日当天**的股本，不能拿报告期的。

> 注意：Non-GAAP 营业利润率来自「新闻稿 + 模型抽取」，是当前最不可靠的字段，落地前应人工核对；
> 部分公司的股本/净债务在 SEC XBRL 中缺失时，对应市值/EV 会显示 n/a。若要生产级精度，建议接入
> 付费数据源（如 Financial Modeling Prep / Alpha Vantage / 行情终端）。

也可以自定义实现 `DataSource` 协议并替换：

```python
from comps_agent.data import DataSource
from comps_agent.models import AnalysisInput

class LiveDataSource(DataSource):
    def load(self) -> AnalysisInput:
        # 1) 行情 API 拉市值/股本/净债务
        # 2) 财报 API 拉 LTM 收入/毛利/增速/Non-GAAP 营业利润率
        # 3) 新闻/并购 API 拉私有与交易锚点
        ...
```

## 五、输出示例

默认输出与参考报告同源同口径：核心可比组（SNOW/MDB/ESTC/TDC）中位数
EV/Revenue 7.4x、EV/GP 10.0x，全组中位数（含 PLTR）EV/Revenue 21.9x；SNOW 自身
EV/Revenue 21.9x、EV/GP 32.6x、Rule of 40 50.4。

> 口径说明：本 agent 的数字是「从原始输入一次性重算」得到的。原始参考报告在
> 市值、EV、营收、毛利率等字段各自做了多次四舍五入，因此少数推导倍数可能与手写
> 报告有 ±0.1 的尾差（例如 MDB EV/Revenue 9.9x vs 9.8x）。这正是「计算引擎可审计、
> 可复现」的代价，也便于换成真实数据源后自动重算。

> 免责声明：本 agent 生成内容基于公开数据与量化分析，仅供参考，不构成投资建议。
