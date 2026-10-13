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

服务本身（FastAPI，`/health`、`/version`、`/jobs` 提交、`/jobs/{id}` 取结果，
`Authorization: Bearer <token>` 鉴权）由本仓库配套代码提供，接口设计见下：

```
POST /jobs   {"name":"x.pdf","data":"<base64>","dpi":200,"max_pages":50}
             -> 202 {"job_id":"...","status":"queued"}
GET  /jobs/{id}
             -> {"status":"queued|running|done|error","text":"...","pages":n,
                 "engine":"...","elapsed":1.2,"error":""}
GET  /health -> {"ok":true,"engine":"...","gpu":"...","vram_gb":6}
```

做成异步任务是刻意的：跨网络 + 扫描件 PDF 往往几十秒起，阻塞式请求容易被断。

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
