# AI 平台 Demo

一个面向金融研究的可扩展 Agent 平台 Demo。

当前已经落地的核心场景包括：金融研究 Agent、同行比较分析、知识库问答、扫描件 OCR、文件脱敏与可编辑 Word 导出、文件台账与跨文件核对。平台把取数、计算、检索、文档处理和报告生成拆成可注册的工具（Skill），由大模型按需编排；金额、倍数、估值和统计结果由确定性代码计算，不交给模型做算术。

> **Windows 用户只需要双击 `start-web-windows.bat`。** 首次运行会自动准备 Python、Node.js、项目虚拟环境和依赖，然后启动局域网网页版。

---

## 一、最短使用路径

### 第 1 步：下载项目

在 GitHub 页面点击：

```text
Code -> Download ZIP
```

下载后解压整个压缩包。不要只复制 `start-web-windows.bat`，启动需要完整的项目目录。

也可以使用 Git：

```bash
git clone https://github.com/25CMo1e/ai-platform-demo.git
```

项目不会把 `.env`、`.venv`、模型缓存和运行输出上传到 GitHub。首次启动时会在本机自动生成。

### 第 2 步：Windows 双击启动

进入解压后的项目文件夹，双击：

```text
start-web-windows.bat
```

启动窗口需要保持打开。关闭窗口后，网页服务也会停止。

首次启动会自动完成：

1. 检查项目 `.venv`；
2. 没有 Python 时，下载官方 Python 3.12 便携环境到 `.bootstrap`；
3. 没有 Node.js 时，下载官方 Node.js LTS 便携版到 `.bootstrap`；
4. 安装 `requirements.txt` 中的 Python 依赖；
5. 从 `.env.example` 生成本机 `.env`；
6. 检查服务器1 的对话、向量化和 OCR 模型是否可访问；
7. 自动安装项目内置的 iFinD Skill；
8. 启动网页服务并打开本机浏览器。

首次启动需要能够访问 Python、Node.js、pip 源和公司内网模型网关，时间可能需要几分钟。

### 第 3 步：填写模型配置

如果 `.env` 还没有填写，启动程序会自动打开记事本。

按照部署人员提供的信息填写模型网关配置，不要把自己的真实 Key 提交到 GitHub。主要变量包括：

```dotenv
DEEPSEEK_API_KEY=
DEEPSEEK_BASE_URL=
DEEPSEEK_MODEL=
KB_LLM_MODEL=

KB_EMBEDDING_API_KEY=
KB_EMBEDDING_BASE_URL=
KB_EMBEDDING_MODEL=

COMPS_OCR_TOKEN=
COMPS_OCR_URL=
COMPS_OCR_MODEL=
```

保存并关闭记事本后，启动程序会继续检查配置和服务连接。

如果公司要求每个使用者使用独立 Key，请分别申请和填写，不要把共享 Key 写进代码或 README。

### 第 4 步：配置 iFinD Key

网页打开后，点击右上角的 **「iFinD 设置」**：

1. 查看当前 Skill 安装状态；
2. 填写自己的 iFinD MCP API Key；
3. 保存后下一次工具调用立即生效，无需重启网页。

iFinD Key 保存在本机 Skill 的配置目录中，不写入项目仓库、不回显、不进入浏览器存储。

如果自动安装失败，可以双击：

```text
install-ifind-skill.bat
```

手动安装或修复。

---

## 二、同事如何访问

### 1. 找到共享地址

主机启动成功后，启动窗口会打印类似下面的内容：

```text
本机地址：http://127.0.0.1:8765/
同事访问：http://192.168.1.23:8765/?token=comps-xxxxxx
```

把 **「同事访问」这一整条链接** 发给同一办公网络的同事。

不要发送：

```text
http://127.0.0.1:8765/
http://localhost:8765/
```

`127.0.0.1` 永远只代表访问者自己的电脑。

### 2. 同事使用浏览器打开链接

同事直接在浏览器打开带 `?token=` 的链接即可。访问口令会写入浏览器 Cookie，之后通常不需要重复输入。

如果终端没有显示「同事访问」地址，可以在主机执行：

```powershell
ipconfig
```

找到当前正在联网的网卡，例如：

```text
IPv4 Address. . . . . . . . . . . : 192.168.1.23
Default Gateway . . . . . . . . . : 192.168.1.1
```

然后使用：

```text
http://192.168.1.23:8765/?token=你的访问口令
```

不要使用以下地址发给普通同事：

- `127.0.0.1`：只能访问本机；
- `100.x.x.x`：通常是 Tailscale 等组网地址，未加入组网的电脑不能访问；
- `192.168.111.x`、`192.168.114.x`：常见 VMware 虚拟网卡地址；
- `172.x.x.x`：如果是 WSL、Docker 或虚拟网卡，也不一定是办公室局域网地址。

### 3. Windows 防火墙放行

首次启动如果 Windows 弹出“允许 Python 接受传入网络连接”，请选择允许。

没有弹窗但同事连不上时，在主机上 **以管理员身份打开 PowerShell**，执行：

```powershell
New-NetFirewallRule -DisplayName "AI Platform Demo 8765" `
  -Direction Inbound -Protocol TCP -LocalPort 8765 -Action Allow -Profile Any
```

然后确认服务监听地址：

```powershell
netstat -ano | findstr :8765
```

正常应该看到：

```text
0.0.0.0:8765    LISTENING
```

如果只看到 `127.0.0.1:8765`，说明服务没有按局域网模式启动。

### 4. 同事无法访问时怎么判断

让同事在自己的电脑上执行：

```powershell
Test-NetConnection 主机的局域网IP -Port 8765
```

例如：

```powershell
Test-NetConnection 192.168.1.23 -Port 8765
```

| 现象 | 常见原因 | 处理方式 |
|---|---|---|
| `TcpTestSucceeded : False`，连接超时 | 防火墙、不同网段、WiFi AP 隔离 | 放行 8765；检查双方 IP 和网关；联系网络管理员 |
| `Connection refused` | 网页服务已停止或端口错误 | 回到主机检查启动窗口和 `netstat` |
| 能打开但提示 401/403 | 访问口令错误、链接缺少 `?token=` | 使用主机打印的完整链接 |
| 页面能打开但 Agent 报模型网关错误 | 内网模型网关不可达 | 检查 VPN、公司路由和 `.env` 配置 |
| 本机能开、同事不能开 | 多半是防火墙或网络隔离 | 优先执行端口测试和防火墙规则 |

同一个办公室、连接同一个 WiFi 名称，并不代表一定在同一个可互访局域网。访客 WiFi、VLAN、AP 客户端隔离都会阻止同事访问主机。

> 当前共享口令只用于降低误访问风险，不是完整的身份认证系统。不要把 8765 端口直接映射到公网。需要跨公网访问时，应使用公司 VPN、HTTPS 反向代理和正式账号体系。

---

## 三、项目功能

| 模块 | 入口 | 说明 |
|---|---|---|
| 金融研究 Agent | 网页「金融研究 Agent」 | 自然语言提问，自主选择取数、计算、检索、制表和报告工具 |
| 同行比较分析 | Agent 中提出“同行分析” | 解析目标与可比公司，获取财务和行情，生成估值表、图表和固定结构报告 |
| 知识库问答 | 网页「知识库问答」 | 本地资料分类入库，关键词与向量混合检索，回答带引用 |
| OCR 对照 | 网页「OCR 对照」 | 检查扫描件和图片的文本识别结果 |
| 文件脱敏 | 网页「文件脱敏」 | PDF、图片、Word 等转换为可编辑 Word，支持规则或关键词脱敏 |
| 文件台账 | Agent 工具 `gov_scan` | 扫描一组文件，提取关键指标并核对跨文件差异 |
| 多轮会话 | 网页对话区 | 保存消息、附件、工具过程、报告和生成文件 |
| iFinD 设置 | 网页右上角 | 查看 Skill 状态并更换本机 iFinD API Key |

系统的设计原则是：

1. **模型负责理解、规划和调用工具；代码负责可复核的计算。**
2. **每个工具都有明确输入输出、数据等级和审计记录。**
3. **优先使用公司内网模型，不加载本地 OCR 或本地向量模型。**
4. **报告中的关键数字保留来源、计算口径和生成过程。**
5. **敏感 Key 只保存在本机，不进入 Git。**

---

## 四、总体架构

```text
┌──────────────────────────────────────────────────────────────┐
│                         浏览器界面                            │
│        金融研究 Agent / 知识库 / OCR / 文件脱敏               │
└──────────────────────────────┬───────────────────────────────┘
                               │ HTTP 8765 + 访问口令
                               ▼
┌──────────────────────────────────────────────────────────────┐
│ comps_agent/gui.py                                           │
│ 本地 HTTP 服务、页面路由、鉴权、上传与下载、SSE/接口          │
└───────────────┬───────────────────────────────┬──────────────┘
                │                               │
                ▼                               ▼
┌──────────────────────────────┐   ┌────────────────────────────┐
│ AgentApiService / AgentJob    │   │ 知识库、OCR、文档、脱敏      │
│ 会话、任务、事件、结果持久化   │   │ 独立业务模块                │
└───────────────┬──────────────┘   └──────────────┬─────────────┘
                │                                  │
                ▼                                  ▼
┌──────────────────────────────┐   ┌────────────────────────────┐
│ LangChain create_agent        │   │ SQLite / 本地索引 / 缓存    │
│ 模型规划 + 工具调用循环        │   │ BM25 + 向量 + 原始文件       │
└───────────────┬──────────────┘   └──────────────┬─────────────┘
                │                                  │
                ▼                                  ▼
┌──────────────────────────────┐   ┌────────────────────────────┐
│ 统一 Tool Registry            │   │ 文档解析与版式还原          │
│ schema / 白名单 / scope / 审计│   │ PDF / Office / 图片          │
└───────┬───────────────┬──────┘   └──────────────┬─────────────┘
        │               │                         │
        ▼               ▼                         ▼
┌──────────────┐ ┌──────────────┐        ┌────────────────────┐
│ 同花顺 iFinD │ │ 确定性金融    │        │ 服务器1 内网模型    │
│ MCP / Node   │ │ 计算与报告    │        │ LLM / Embedding/OCR│
└──────────────┘ └──────────────┘        └────────────────────┘
```

### 一次 Agent 请求的生命周期

```text
用户问题
  -> gui.py 校验访问口令并创建任务
  -> AgentApiService 创建或恢复会话
  -> AgentRuntime 组装上下文、附件和工具白名单
  -> LangChain Agent 调用内网 LLM
  -> LLM 选择工具并生成工具参数
  -> Tool Registry 校验参数、数据范围并执行
  -> iFinD / 知识库 / OCR / 文档 / 计算工具返回结构化结果
  -> 模型根据工具结果组织回答
  -> 回答、图表、报告和附件写入会话目录
  -> 浏览器展示结果并允许下载
```

关键点：

- 模型只看到必要摘要，完整工具结果落盘保存；
- 每个问题有工具调用次数上限，避免无限循环和失控消耗；
- 报表、估值倍数、TTM、EV、情景价值和图表由 Python 代码生成；
- 需要固定报告时会走预定义 Skill，不由模型自由改写核心结构。

---

## 五、代码结构

```text
ai-platform-demo/
├─ start-web-windows.bat        # Windows 用户双击的总入口
├─ bootstrap-windows.ps1        # 下载/校验 Python、Node.js，准备启动环境
├─ install-ifind-skill.bat      # 手动安装或修复 iFinD Skill
├─ gui.py                       # 网页版 Python 入口
├─ agent.py                     # 命令行 Agent 入口
├─ requirements.txt             # Python 运行依赖
├─ .env.example                 # 配置模板，不包含真实 Key
│
├─ comps_agent/
│  ├─ gui.py                    # HTTP 服务、路由、静态页面、下载接口
│  ├─ windows_launcher.py       # Windows 环境、.venv、依赖、.env 启动逻辑
│  ├─ agent_api.py              # Agent 任务、事件和会话接口
│  ├─ agent_runtime.py          # 运行时会话和任务编排
│  ├─ agent_service.py          # 报告生成和业务服务适配
│  ├─ agent_session.py          # 会话、消息和产物持久化
│  ├─ langchain_runtime.py      # LangChain Agent、模型适配、中间件
│  ├─ tools.py                  # Skill/工具注册表、参数校验、审计
│  │
│  ├─ llm.py                    # 内网 OpenAI 兼容模型客户端
│  ├─ embedding.py              # 内网 Embedding 网关客户端
│  ├─ ocr.py                    # 内网 PaddleOCR-VL 网关与缓存
│  │
│  ├─ mcp_client.py             # MCP 客户端
│  ├─ mcp_bridge.js             # Node.js MCP 桥
│  ├─ mcp_tools.py              # MCP 工具注册
│  ├─ mcp_finance.py            # 金融数据标准化
│  ├─ ifind_installer.py        # iFinD Skill 自动安装
│  ├─ ifind_settings.py         # iFinD Key 本地设置接口
│  │
│  ├─ kb.py                     # SQLite 知识库、全文索引、混合检索
│  ├─ kb_qa.py                  # 知识库问答与引用
│  ├─ table_index.py            # Excel/Word 结构化表格索引
│  ├─ table_query.py            # 受控结构化查询
│  │
│  ├─ documents.py              # PDF/Office/图片解析与统一文档接口
│  ├─ page_layout.py            # 页面坐标、版式和 Word 还原
│  ├─ desens.py                 # 脱敏规则和遮罩
│  ├─ export.py                 # DOCX/PDF/CSV 等导出
│  ├─ gov.py                    # 文件台账、跨文件差异核对
│  │
│  ├─ plan.py                   # 需求解析和分析计划
│  ├─ peer_analysis.py          # 同行比较流程
│  ├─ peer_tables.py            # 同行比较表格
│  ├─ finance_math.py           # TTM、EV、倍数、情景估值
│  ├─ metrics.py                # 指标计算
│  ├─ charts.py                 # SVG 图表
│  ├─ report.py                 # 报告模板和渲染
│  └─ webui/                    # 前端页面、脚本和样式
│
├─ vendor/ifind-finance-data/   # 内置的官方 iFinD Skill
├─ tests/                       # Python 与前端测试
├─ docs/                        # 开发和评测辅助脚本
├─ output/                      # 本地运行产物，不提交到 Git
├─ KB_DESIGN.md                 # 知识库设计说明
└─ ROADMAP.md                   # 平台演进路线
```

### 各层职责

#### 1. 启动与接入层

- `start-web-windows.bat` 是用户入口；
- `bootstrap-windows.ps1` 负责准备 Python 和 Node.js；
- `windows_launcher.py` 负责 `.venv`、依赖、`.env` 和网页启动；
- `comps_agent/gui.py` 负责浏览器访问、鉴权、上传、下载和页面接口。

Windows 一键启动最终执行的核心命令等价于：

```powershell
.venv\Scripts\python.exe gui.py --lan --port 8765
```

其中 `--lan` 会绑定 `0.0.0.0`，允许同一局域网内的同事访问。

#### 2. Agent 编排层

- `langchain_runtime.py` 使用 LangChain `create_agent` 构建模型与工具的循环；
- `AgentMiddleware` 负责工具调用上限、审计、固定报告终止和结果落盘；
- `agent_api.py` 和 `agent_runtime.py` 管理异步任务、事件和会话；
- `agent_session.py` 保存消息、上传文件、工具原始结果和最终产物。

#### 3. 工具注册层

所有能力统一注册在 `tools.py`：

- 工具名称、标题和说明；
- JSON Schema 参数；
- 只读/写入属性；
- 数据等级，例如 `internal`；
- 审计附加信息；
- 实际 Python handler。

模型不能直接执行任意代码。它只能调用白名单里的工具，工具参数需要经过校验，调用结果写入：

```text
output/tool_calls.jsonl
```

#### 4. 模型层

当前只保留服务器1 的内网模型链路，不加载本地 GPU OCR 或本地向量模型：

| 能力 | 模型 | 主要配置 |
|---|---|---|
| 对话 / Agent / 知识库问答 | `Qwen36-35B-A3B-QxJr` | `DEEPSEEK_MODEL`、`KB_LLM_MODEL` |
| 向量化 | `Qwen3-Embedding-8B-o9w2` | `KB_EMBEDDING_MODEL` |
| OCR | `PaddleOCR-VL-15-wZUI` | `COMPS_OCR_MODEL` |

三个服务使用 OpenAI 兼容接口。变量名保留 `DEEPSEEK_*` 是为了兼容已有代码，并不代表只支持 DeepSeek。

#### 5. 知识库层

资料按分类入库到本地 SQLite：

```text
kb/projects/<分类>/index.db
```

检索流程：

```text
用户问题
  -> FTS5/BM25 关键词召回
  -> 内网 Embedding 向量召回
  -> RRF 倒数排名融合
  -> 返回带来源和章节的片段
  -> 内网 LLM 根据片段生成回答和引用
```

特点：

- 支持文本块和结构化表格；
- Excel/Word 表格会保存表头、类型化单元格和行记录；
- 常见统计问题优先走受控 SQL 查询；
- 模型不直接执行 SQL；
- 更换向量模型后可以重建向量索引；
- 向量服务不可用时可以按配置降级为 BM25，不会静默伪造向量结果。

#### 6. 文档与 OCR 层

统一的文档读取策略：

```text
PDF / Word / Excel / PPT / 图片
  -> 优先本地解析
  -> 检查文本完整性和可读性
  -> 扫描件、乱码或无文字层才调用内网 OCR
  -> 结果再次进行质量检查
  -> 进入 Agent 上下文或知识库
```

OCR 结果按文件哈希、DPI、页数策略和模型指纹缓存，避免同一文件重复识别。

文件转 Word 支持：

- 数字版 PDF 按坐标还原版式和分页；
- 扫描件按 OCR 结构还原；
- 真表格、图片和基础样式；
- 手机号、身份证、银行卡、邮箱、统一社会信用代码、金额和自定义关键词脱敏；
- 可选择标签替换或保留头尾。

#### 7. 金融数据与同行比较层

外部金融数据来自同花顺 iFinD MCP，通过 Node.js 桥接。项目内置官方 `ifind-finance-data` Skill，首次启动自动安装。

同行比较能力拆成一组可组合 Skill：

1. `resolve_peer_set`：确认目标公司和候选可比组；
2. `fetch_peer_dataset`：批量取数并统一口径；
3. `build_peer_tables`：生成估值、经营、范围和质量表；
4. `build_peer_charts`：生成估值、增长利润率和气泡图；
5. `analyze_peer_structure`：生成行业结构分析；
6. `run_peer_analysis`：串联取数、计算、制表、作图和报告；
7. `export_peer_report`：导出 Word/PDF。

核心计算规则：

- 利润表使用 TTM：本期累计 + 上年全年 - 上年同期累计；
- 资产负债表使用最新报告期时点值；
- 市值使用交易日价格 × 交易日股本；
- 汇率来自 MCP EDB，取不到可靠汇率时不生成跨币种倍数；
- EV、TTM、估值倍数和情景估值由 `finance_math.py` 计算；
- 银行、券商、保险等金融机构会单独处理，避免直接使用不适合的 EV 倍数规则。

#### 8. 产物与审计层

每次任务会保存：

```text
output/agent_sessions/<session-id>/
├─ uploads/     # 用户附件
├─ raw/         # 完整工具返回结果
├─ charts/      # SVG 图表
└─ ...          # 报告和导出文件
```

好处是：

- 会话之间可以恢复；
- 报告数字可以追溯；
- 模型上下文只接收摘要，减少超长上下文；
- 出问题时可以检查原始工具结果，而不是只看模型最终回答。

---

## 六、配置说明

完整模板见 `.env.example`。最常用的变量如下。

### 模型网关

| 变量 | 作用 |
|---|---|
| `DEEPSEEK_API_KEY` | 内网对话模型 API Key |
| `DEEPSEEK_BASE_URL` | OpenAI 兼容网关地址 |
| `DEEPSEEK_MODEL` | Agent 使用的对话模型 |
| `KB_LLM_MODEL` | 知识库问答使用的对话模型 |

### 内网向量模型

| 变量 | 作用 |
|---|---|
| `KB_VECTOR_ENABLED` | 是否启用向量召回 |
| `KB_EMBEDDING_BASE_URL` | 内网 Embedding 网关地址 |
| `KB_EMBEDDING_API_KEY` | Embedding API Key |
| `KB_EMBEDDING_MODEL` | Embedding 模型名 |
| `KB_EMBEDDING_BATCH_SIZE` | 批处理大小 |
| `KB_VECTOR_FALLBACK_TO_BM25` | 向量不可用时是否降级到 BM25 |

### 内网 OCR

| 变量 | 作用 |
|---|---|
| `COMPS_OCR_URL` | PaddleOCR-VL 网关地址；留空则关闭 OCR 兜底 |
| `COMPS_OCR_TOKEN` | OCR API Key |
| `COMPS_OCR_MODEL` | OCR 模型名 |
| `COMPS_OCR_DPI` | PDF 扫描页渲染 DPI |
| `COMPS_OCR_MAX_PAGES` | 单文件 OCR 页数限制，0 表示不限制 |
| `COMPS_OCR_ALLOW_PUBLIC` | 是否允许把内部材料发往公网端点，默认不允许 |

### 网页与共享

| 变量 | 作用 |
|---|---|
| `COMPS_GUI_PORT` | 网页端口，默认 `8765` |
| `COMPS_GUI_TOKEN` | 局域网共享访问口令 |

### iFinD

iFinD API Key 不放在 `.env`，而是通过网页「iFinD 设置」写入本机 Skill 配置：

```text
~/.codex/skills/ifind-finance-data/config/mcp_config.json
```

如果 Skill 安装在其它目录，可在 `.env` 设置：

```dotenv
IFIND_MCP_SKILL_DIR=绝对路径
```

---

## 七、手动启动与开发

### Windows 推荐方式

直接双击：

```text
start-web-windows.bat
```

### macOS / Linux 手动启动

要求 Python 3.10+，推荐 Python 3.12；iFinD 取数需要 Node.js 14+。

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python gui.py --lan --token 你的访问口令
```

macOS 也可以尝试双击：

```text
启动网页版.command
```

### 本机模式

只允许当前电脑访问：

```bash
python gui.py
```

打开：

```text
http://127.0.0.1:8765/
```

### 命令行使用

```bash
python agent.py "帮我做 XX 公司的同行分析，可比公司包括 A、B、C"
```

带材料一起分析：

```bash
python agent.py "帮我分析 XX 公司" --files 公司介绍.pdf 财务摘要.xlsx
```

启用模型润色：

```bash
python agent.py "帮我做同行分析" --llm
```

### 测试

```bash
.venv/bin/python -m unittest discover -s tests -t . -v
node tests/test_agent_ui.mjs
node tests/test_kb_qa_ui.mjs
```

Windows 使用：

```powershell
.venv\Scripts\python.exe -m unittest discover -s tests -t . -v
```

真实 MCP 冒烟测试会消耗少量 iFinD 请求额度：

```powershell
.venv\Scripts\python.exe tests\agent_live_smoke.py
```

---

## 八、常见问题

### 1. 首次启动很慢

首次运行需要下载运行环境、安装依赖、校验模型网关并安装 iFinD Skill。后续启动会快很多。

### 2. 提示找不到 Python

不要手动安装，先直接重新双击 `start-web-windows.bat`。启动引导会尝试下载官方 Python 到项目内的 `.bootstrap`。

如果公司网络无法访问 python.org，需要配置代理、内部镜像，或由管理员预先安装 Python 3.12。

### 3. 同事无法访问网页

按顺序检查：

1. 主机窗口不能关闭；
2. 使用「同事访问」链接，不要用 `127.0.0.1`；
3. `netstat -ano | findstr :8765` 是否监听在 `0.0.0.0`；
4. Windows 防火墙是否放行 8765；
5. 双方是否在同一可互访网段；
6. WiFi 是否启用了客户端隔离或访客网络隔离。

### 4. 页面能打开，但 Agent 提示模型不可用

检查：

- 当前电脑是否能访问公司内网模型网关；
- `.env` 中 API Key 和网关地址是否正确；
- 是否需要连接公司 VPN；
- 模型名是否仍然有效；
- 启动窗口打印的网关自检结果。

### 5. 知识库显示“向量未就绪”

可能是：

- 没有使用项目 `.venv` 启动；
- `KB_EMBEDDING_*` 未配置；
- 内网 Embedding 模型不可达；
- 更换模型后还没有重建向量索引。

可以使用 `kb_vector status` 查看状态，再用 `kb_vector rebuild` 补算。

### 6. iFinD 查询失败

检查：

- 网页右上角「iFinD 设置」中是否填写了自己的 Key；
- Skill 是否已经安装；
- Node.js 是否可用；
- 当前电脑是否能访问 iFinD MCP 服务；
- 是否只是单个工具或数据权限不可用。

### 7. `.venv` 要不要拷贝给别人

不要。

`.venv` 包含本机 Python 解释器、依赖路径和缓存，跨电脑复制容易失效。其他人下载项目后首次双击 `start-web-windows.bat`，程序会自动重建。

### 8. API Key 会不会被上传到 GitHub

不会。以下内容默认被 `.gitignore` 忽略：

```text
.env
.venv/
.bootstrap/
.cache/
output/
```

iFinD Key 保存在用户目录下的 Skill 配置中，也不进入项目仓库。

---

## 九、当前边界与后续方向

当前版本是内网可用的 Demo，不是公网 SaaS 成品：

- 网页服务使用 Python 标准库 HTTP Server；
- 会话和知识库使用本地 SQLite；
- 局域网访问口令是粗粒度访问控制；
- 没有正式账号、组织权限、HTTPS 和审计后台；
- 长任务依赖单机进程，不适合直接承担高并发生产流量。

后续演进方向见 [ROADMAP.md](./ROADMAP.md)，知识库设计细节见 [KB_DESIGN.md](./KB_DESIGN.md)。

如果要部署到公网，建议增加：

1. Nginx 或其他反向代理；
2. HTTPS；
3. 公司 SSO/账号体系；
4. 独立任务队列；
5. 持久化数据库与备份；
6. 更细粒度的数据权限和审计。

---

## 十、一句话总结

**下载项目后，在 Windows 主机双击 `start-web-windows.bat`，填写本机模型和 iFinD Key，把启动窗口打印的「同事访问」链接发给同一局域网同事即可使用；代码侧由 Web 接入层、Agent 编排层、统一工具层、内网模型层和确定性金融计算层组成。**
