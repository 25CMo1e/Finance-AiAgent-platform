# Windows 侧 OCR 服务（给 Mac 上的 comps agent 远程调用）

拓扑：**Windows 固定在一处当对端，Mac 随身移动当调用方**。
两台机器用 Tailscale 组成私有虚拟局域网，Mac 通过 Tailscale 地址访问本服务；
Mac 只有在本地解析失败 / 解析质量不合格时才来调用。

## 0. 先探测环境

在 Windows 上（已装 Python 3.10+）直接跑，零依赖：

```
python check_env.py
```

按输出的「结论」决定走哪条引擎路线，再往下走。

> 本机实测：Python 3.12.7 / RTX 3060 Laptop 6144 MiB / 驱动 560.76（对应 CUDA 12.6）。
> 也就是说 GPU 索引要用 **cu126**。

## 1. 安装（在 `windows_ocr/` 目录下）

先建独立虚拟环境，别装进 conda base（base 里混 paddle-gpu 很容易把依赖搅乱）：

```
python -m venv .venv
.venv\Scripts\activate
python -m pip install --upgrade pip
```

**路线 A（首选，GPU）：**

```
python -m pip install paddlepaddle-gpu -i https://www.paddlepaddle.org.cn/packages/stable/cu126/
python -m pip install -r requirements-gpu.txt
python check_env.py
```

`check_env.py` 里 `paddle.device.cuda.device_count()` 大于 0 才算成功。
如果报 cuDNN DLL 缺失，单独装匹配 cu126 的 cuDNN 并把它的 `bin` 加进 PATH。

**路线 C（兜底，CPU）：**

```
python -m pip install -r requirements-cpu.txt
```

首次运行会联网下载模型权重（一次性）。

## 2. 引擎路线

| 路线 | 装什么 | 适合 | 6GB 显存 |
|---|---|---|---|
| **A. PP-StructureV3（GPU，首选）** | `paddlepaddle-gpu` + `paddleocr` | 中文 + 表格 + 版面还原，输出 Markdown | 够用，batch=1 |
| B. PaddleOCR-VL（torch） | `torch`(cu121) + `transformers` | 精度更高、版面更复杂 | 0.9B 模型，够用 |
| C. RapidOCR（CPU，兜底） | `rapidocr-onnxruntime` | CUDA 装不动时保证服务可用 | 不占显存 |

路线 A 的 CUDA/cuDNN 版本匹配是主要坑点；装完务必再跑一次 `check_env.py` 确认
`paddle.device.cuda.device_count()` 大于 0。

## 3. 起服务

**最省事的办法**：直接跑仓库里带的脚本，它会自动切到正确的目录、用虚拟环境里的
Python，并设好子模块裁剪：

```powershell
cd E:\ai-platform-demo-main\windows_ocr
.\start-service.ps1
```

或者在资源管理器里双击 `start-service.cmd`。口令按「环境变量 → 同目录 `.env` → 不校验」
的顺序取，所以把 `COMPS_OCR_TOKEN=...` 写进 `windows_ocr\.env` 就不用每次设了
（`.env` 已被 `.gitignore` 忽略）。

> 脚本里的提示信息是英文的，这是故意的：**Windows PowerShell 5.1 读取没有 BOM 的
> UTF-8 脚本时会按系统 ANSI 码页解码**，中文会变成乱码。脚本本身能跑，但输出没法看，
> 所以干脆保持纯 ASCII，中文说明放在这份 README 里。

**PowerShell**（注意 PowerShell 里设环境变量是 `$env:名="值"`，`set 名=值` 是 cmd 的写法，
在 PowerShell 里不会生效）：

```powershell
cd E:\ai-platform-demo-main\windows_ocr
.\.venv\Scripts\Activate.ps1
$env:COMPS_OCR_TOKEN="换成一个你自己的口令"
python -m uvicorn app.main:app --host 0.0.0.0 --port 8766
```

cmd.exe 下则是：

```bat
cd /d E:\ai-platform-demo-main\windows_ocr
call .venv\Scripts\activate.bat
set COMPS_OCR_TOKEN=换成一个你自己的口令
python -m uvicorn app.main:app --host 0.0.0.0 --port 8766
```

**`--host 0.0.0.0` 不能省**：省掉它 uvicorn 默认只绑 `127.0.0.1`，本机 curl 通、
从 Mac 一律连不上（现象是 Mac 那边 curl 直接 "Couldn't connect"）。

服务一旦起来：找台机器 `curl http://<Tailscale IP>:8766/health` 应返回 `ok: true`。
首次启动会把模型加载进显存（几十秒），所以第一次 `/health` 可能慢，是正常的。

自检三连（发现连不上时按这个顺序查）：

```powershell
netstat -ano | findstr :8766                  # 有没有在监听？期望 0.0.0.0:8766 LISTENING
curl http://127.0.0.1:8766/health             # 服务本身好不好？（绕开网络）
curl http://<本机 Tailscale IP>:8766/health   # 绑定范围对不对？（绕开防火墙）
```

服务本身（FastAPI，`/health`、`/version`、`/jobs` 提交、`/jobs/{id}` 取结果，
`Authorization: Bearer <token>` 鉴权）由本仓库配套代码提供，接口设计见下：

```
POST /jobs   {"name":"x.pdf","data":"<base64>","dpi":200,"max_pages":0}
             -> 202 {"job_id":"...","status":"queued"}
GET  /jobs/{id}
             -> {"status":"queued|running|done|error","text":"...","pages":n,
                 "engine":"...","elapsed":1.2,"error":""}
GET  /health -> {"ok":true,"engine":"...","gpu":"...","vram_gb":6}
```

做成异步任务是刻意的：跨网络 + 扫描件 PDF 往往几十秒起，阻塞式请求容易被断。
`max_pages=0` 表示处理整份文件；服务端环境变量 `COMPS_OCR_MAX_PAGES` 也默认是 0。
如果显式配了正数，服务端会继续按该值限流，修改后需要重启 OCR 服务。

## 4. 开机自启 + 防休眠（无人现场值守）

```
:: 用 NSSM 把 uvicorn 注册成 Windows 服务（开机自启、崩溃自拉起）
nssm install CompsOCR "C:\path\to\windows_ocr\.venv\Scripts\python.exe" "-m uvicorn app.main:app --host 0.0.0.0 --port 8766"
nssm start CompsOCR

:: 禁止睡眠 / 休眠（笔记本还要保持电源插着）
powercfg /change standby-timeout-ac 0
powercfg /change hibernate-timeout-ac 0
```

## 5. 组网（Tailscale）

1. Windows 装 Tailscale 并登录，记下设备名（如 `ocr-win`）。
2. Mac 装 Tailscale，登同一账号。
3. 用 Tailscale ACL 把 8766 **只授权给 Mac 这台设备**，不要放开给整个 tailnet。
4. 验收：Mac 上 `curl http://ocr-win:8766/health`。

## 6. 安全与数据边界

- 端口对 Tailscale 网内可见，务必保留 Bearer token，别裸奔。
- 这些是内部尽调材料：Tailscale 是设备间端到端加密、协调服务器看不到明文，
  与项目「内部数据不出网」的立场一致；不要改用会在边缘终止 TLS 的公网隧道方案。
- Mac 侧的 `comps_agent/documents.py` 数据边界判断（`_is_private_endpoint`）
  目前不认 `100.64.0.0/10`，接入时要把 Tailscale 网段补进去。

## 7. 磁盘占用：依赖在项目盘，权重默认在 C 盘

分三类，落点不一样：

| 东西 | 默认落点 | 说明 |
|---|---|---|
| pip 装的依赖 | `.venv\Lib\site-packages`（项目所在盘，即 E 盘） | 已经在 E 盘，不用管 |
| **PaddleX/PaddleOCR 模型权重** | `C:\Users\<你>\.paddlex` | **默认在 C 盘**，PP-StructureV3 首次运行会下几百 MB |
| pip 下载缓存 / HF 缓存 / 临时文件 | `C:\Users\<你>\AppData\Local\pip\Cache`、`.cache\huggingface`、`%TEMP%` | 安装期和运行期各占一点 |

服务（`app/engines.py`）在 import paddleocr **之前**会把这几个变量默认指到仓库目录，
用 `setdefault` 写，所以你显式设过的值优先：

```
PADDLE_PDX_CACHE_HOME = <仓库>\.paddlex
HF_HOME               = <仓库>\.hf_cache
```

要让**手动命令**（`check_env.py`、`inspect_paddle.py`）也落到 E 盘，先在 PowerShell 里设一次：

```
$env:PADDLE_PDX_CACHE_HOME="E:\ai-platform-demo-main\.paddlex"
$env:HF_HOME="E:\ai-platform-demo-main\.hf_cache"
python check_env.py
```

想让 pip 的下载缓存也离开 C 盘：`python -m pip config set global.cache-dir E:\ai-platform-demo-main\.pip-cache`。

用 NSSM 把服务注册成 Windows 服务时，这两个变量**也要写进服务**，否则服务进程会退回
C 盘默认位置：

```
nssm set CompsOCR AppEnvironmentExtra PADDLE_PDX_CACHE_HOME=E:\ai-platform-demo-main\.paddlex HF_HOME=E:\ai-platform-demo-main\.hf_cache
nssm restart CompsOCR
```

`check_env.py` 的「storage」段会列出这些目录的实际路径和占用，装完模型后跑一次就知道
权重最后落在哪个盘。

## 8. 无人值守：把 Windows 放在家里

拓扑本来就是「Windows 固定、Mac 漫游」，所以机器放家里完全没问题——Tailscale 让网络
位置变得无关紧要，公网 IP / 端口转发 / DDNS 统统不需要。真正的风险不是网络，而是
**没人在现场时机器自己趴下**。按下面这套配完，才算能长期放着不管。

### 电源与开机

```
:: 插电时不睡眠 / 不休眠
powercfg /change standby-timeout-ac 0
powercfg /change hibernate-timeout-ac 0
powercfg /change monitor-timeout-ac 15
```

* 笔记本还要设「合上盖子不睡眠」（电源选项 → 关闭盖子的功能 → 不采取任何操作）。
* **BIOS/UEFI 里把“断电恢复后自动开机”打开**（AC Power Recovery / Restore on AC Power
  Loss 之类）。家里跳一次闸，这是唯一能让它自己爬起来的地方。
* 笔记本长期当服务器：电池常满 + 持续发热会加速老化，有条件就设充电阈值，或干脆用
  小主机。风扇噪音也要考虑——它整晚都在跑。

### 开机自启

* Tailscale 装完默认就是 Windows 服务，登录前就联网，不用管。
* OCR 服务用 NSSM 注册（见第 4 节），并确认 `nssm get CompsOCR AppEnvironmentExtra`
  里有模型缓存变量。
* 远程控制软件也要设成开机自启，否则重启后你就进不去了。

### Windows 更新

设置 → Windows 更新 → 活动时间，避开你的使用时段；高级选项里关掉「自动重启」。
半夜自动更新重启是无人值守最常见的"事故"。

### 远程控制那台机器

| 方式 | 说明 |
|---|---|
| **Tailscale + RDP** | 首选。远程桌面走组网地址，不用暴露端口。注意 Windows 家庭版没有 RDP 服务端 |
| Tailscale + ToDesk / AnyDesk / 向日葵 | 家庭版、或者想要更低延迟时用 |
| 仅 ToDesk / 向日葵 | 不装 Tailscale 也能用，但那就多依赖一个第三方中转 |

不用 RDP 的时候不必把 8766 之外的东西暴露出去；**也不要把 8766 映射到公网**。

### 家里的上行带宽才是瓶颈

Mac 要把整份 PDF 上传到你家，这条路上限取决于家庭宽带的**上行**速率。
几百页 300 DPI 的扫描件可能非常大，慢的话要几十分钟。可以把 `COMPS_OCR_DPI` 降到 150、
上传前先用系统工具压一遍 PDF；需要临时缩短测试时间时，再把
`COMPS_OCR_MAX_PAGES` 设为正数。

### 收工前的验收：做一次断电演练

人在家的时候，直接长按电源键强制关机再开机（不是重启），然后：

1. `tailscale status` 能看到它自己回来；
2. Mac 上 `curl http://<win 名>:8766/health` 返回 `ok: true`；
3. 跑一份扫描件走完整条链路。

三项都过，才算真的可以长期放着。断网 / 断电期间 Mac 侧会优雅降级（退回原来的
「疑似扫描件」提示），不会卡住主流程。

## 9. 整页方向分类默认打开

服务构造流水线时会显式打开 `use_doc_orientation_classify`（Paddle 的默认值是 `False`）。
**它是把横躺的扫描页转正的那一环**，关着的时候表格的列序会按横躺的坐标去算。

实测：一份 43 页的增资协议里有一页整页旋转 90°，关着时那张表的表头 9 列全部错位
（「序号」跑到第 7 列）；把那张图手动转正后，表头与原文列序一字不差。

想关掉做对照实验：在 `.env` 里设 `COMPS_OCR_DISABLE=orientation` 后重启服务。

## 10. 已知问题：横躺的表格会整列错位

**现象**：某一页整页旋转 90°（内容横躺，但 PDF 的 `/Rotate` 是 0），那页上的表格
表头会整列错位——例如「序号」跑到第 7 列，其余列跟着位移。

**已经查清的部分**（实测证据）：

* 方向模块**在工作**：一张 180° 倒置的正文页，41 行里只有 3 个标点不同，其余逐字读对；
* 但它的纠正结果**没有传给表格结构那一步**——表格的单元格顺序仍按原始朝向的坐标计算；
* 所以只要"原始朝向"是正的，表头就是对的；否则就错。**跟内容无关，纯粹是坐标系错配。**

| 输入 | 正文 | 表头 |
|---|---|---|
| 人工转正的图 | 对 | **对** |
| 原样横躺的图 | 对 | 错 |
| 转正后再倒 180° | 对 | 错 |

**已排除的路径**：方向开关（默认已打开）、表格几何拼装（`use_wired/wireless_table_cells_trans_to_html`）、
页面预旋转（改 PDF 的 `/Rotate`）——这三条都碰不到那层坐标系错配。

**实际解法（已实现）**：在送进流水线之前，服务自己用方向模型逐页判角度，把歪页渲染成图、
转正、重建成新 PDF（`engines._Orient`），让"原始朝向"就是正的。重建按
`COMPS_OCR_UPRIGHT_DPI`（默认 110）渲染、页面保持真实物理尺寸，流水线按它固定的
144 DPI 再渲染——等于放大约 1.31 倍，同一张表的四组对照里只有"放大约 1.2~1.44 倍"
这一档判对（1:1、缩小、4 倍都错）。`COMPS_OCR_ORIENT=0` 可关闭这一层。

### 10.1 跨页表格的"残条"会把行界切错（已修复）

跨页表格在本页顶端只剩薄薄一条续行（上一页切走的行尾，例如只有一个「动）。」）时，
结构模型会把下面几行的行界切到行内部：同一张表（三凯协议第 33/34 页），110/120 档下
第 34 页两家公司的内容互相串行、公司名被拼在一起。

**修复**：重建转正页时检测"两条长横线相距 ≤20 磅、带内几乎无字"的残条带，把残条带
上方那条表格边框线擦掉（`engines._fragment_top_strip`）。实测 110/120/144 三档 +
整份 43 页文档端到端，第 34 页都恢复为"残条 + 公司4 + 公司5"三行、内容逐字正确；
正常表头行（实测相距 26.8 磅、带内 9.2% 有字）不会误判；误擦对照（擦掉第 33 页
上边框）表格结构也不受影响。

开关（`.env`）：`COMPS_OCR_FRAGMENT_FIX=0` 关闭修复；`COMPS_OCR_FRAGMENT_GAP_PT`
调整残条带高度上限（默认 20）。
