"""知识库 Embedding 层：本地模型或内网 OpenAI 兼容网关。

设计要点（对应 KB_DESIGN.md 的 P3）：

1. **两种模式**：默认仍从本地目录加载 sentence-transformers 模型；配置了
   ``KB_EMBEDDING_BASE_URL`` 后改为调用内网网关的 ``/v1/embeddings``（如
   ``Qwen3-Embedding-8B-o9w2``）。本地模式强制 ``local_files_only=True`` +
   ``HF_HUB_OFFLINE=1``；远程模式只把分块文本发给配置好的内网地址。
2. **配置集中**：所有可调参数（模型、路径、batch、设备、查询前缀、超时上限）
   都在本模块的 :func:`config` 里读取，业务代码不散落魔法值。
3. **零硬依赖**：本模块只在真正用到向量时 import ``torch`` / ``sentence_transformers``；
   BM25 路径（``kb.py``）在没有这些依赖的 Python 下依然可以 import 和运行。
4. **可诊断**：模型缺失/依赖缺失/加载失败都抛 :class:`EmbeddingUnavailable`，
   附带「怎么修」的中文提示；调用方据此明确降级，不静默假装成功。

环境变量（也可写在项目根目录 .env 里）：

    KB_VECTOR_ENABLED           1/0  是否启用向量检索（默认 1）
    KB_EMBEDDING_BASE_URL       内网网关地址（如 http://10.128.67.9:30031/v1；留空 = 本地模式）
    KB_EMBEDDING_API_KEY        网关鉴权 Bearer Key（远程模式必填）
    KB_EMBEDDING_MODEL          模型名（默认 BAAI/bge-small-zh-v1.5）
    KB_EMBEDDING_DIM            远程向量维度（可选；留空时自动探测）
    KB_EMBEDDING_TIMEOUT        单次网关请求超时秒数（默认 120）
    KB_EMBEDDING_LOCAL_PATH     本地模型目录（默认 <项目>/models/bge-small-zh-v1.5）
    KB_EMBEDDING_DEVICE         cpu / mps / cuda（默认 cpu）
    KB_EMBEDDING_BATCH_SIZE     编码 batch（默认 8）
    KB_EMBEDDING_QUERY_PREFIX   查询侧指令前缀（bge-zh 官方建议，默认见下）
    KB_EMBEDDING_DOC_PREFIX     文档侧前缀（默认空）
    KB_EMBEDDING_MAX_CHARS      单个 chunk 参与编码的最大字符数（默认 512，head+tail 截断）
    KB_VECTOR_AUTO_REBUILD      模型/配置变化时是否自动重建旧向量（默认 1）
    KB_VECTOR_FALLBACK_TO_BM25  向量不可用/不完整时是否降级 BM25（默认 1）
    KB_VECTOR_MAX_SCAN          暴力检索允许的最大向量条数（默认 200000）
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Sequence

ROOT = Path(__file__).resolve().parent.parent

# bge-small-zh-v1.5 官方建议：查询加指令前缀，文档不加。
DEFAULT_QUERY_PREFIX = "为这个句子生成表示以用于检索相关文章："

ENV = {
    "enabled": "KB_VECTOR_ENABLED",
    "base_url": "KB_EMBEDDING_BASE_URL",
    "api_key": "KB_EMBEDDING_API_KEY",
    "model": "KB_EMBEDDING_MODEL",
    "dim": "KB_EMBEDDING_DIM",
    "timeout": "KB_EMBEDDING_TIMEOUT",
    "local_path": "KB_EMBEDDING_LOCAL_PATH",
    "device": "KB_EMBEDDING_DEVICE",
    "batch_size": "KB_EMBEDDING_BATCH_SIZE",
    "query_prefix": "KB_EMBEDDING_QUERY_PREFIX",
    "doc_prefix": "KB_EMBEDDING_DOC_PREFIX",
    "max_chars": "KB_EMBEDDING_MAX_CHARS",
    "auto_rebuild": "KB_VECTOR_AUTO_REBUILD",
    "fallback_to_bm25": "KB_VECTOR_FALLBACK_TO_BM25",
    "max_scan": "KB_VECTOR_MAX_SCAN",
}

# 向量库数据结构版本：切块方式/向量语义发生变化时 +1，旧向量会被判定为过期。
VECTOR_INDEX_VERSION = 1


def _as_bool(raw: Optional[str], default: bool) -> bool:
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on", "y")


def _load_dotenv(path: str = ".env") -> None:
    """把 .env 里的 KB_* 配置读进环境变量（不覆盖已有环境变量）。

    与 ``llm.py`` 的策略一致：只认自己的键，避免顺手把别的配置也塞满环境。
    """

    for candidate in (Path(path), ROOT / path):
        if candidate.exists():
            p = candidate
            break
    else:
        return
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key.startswith("KB_"):
            os.environ.setdefault(key, value.strip().strip('"').strip("'"))


@dataclass(frozen=True)
class EmbeddingConfig:
    enabled: bool
    model: str
    local_path: str
    device: str
    batch_size: int
    query_prefix: str
    doc_prefix: str
    max_chars: int
    auto_rebuild: bool
    fallback_to_bm25: bool
    max_scan: int
    base_url: str = ""
    api_key: str = ""
    timeout: float = 120.0
    requested_dim: int = 0
    index_version: int = VECTOR_INDEX_VERSION

    @property
    def remote(self) -> bool:
        return bool(self.base_url)

    @property
    def fingerprint(self) -> str:
        """文档侧向量语义指纹：配置变了 → 旧向量作废、安全重建。

        只包含影响「文档向量含义」的项；查询前缀只作用于查询，不参与。
        """

        parts = ["gateway" if self.remote else "local", self.model]
        if self.remote:
            parts.append(self.base_url)
        parts += [self.device, self.doc_prefix,
                  str(self.max_chars), str(self.index_version)]
        raw = "|".join(parts)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    @property
    def model_key(self) -> str:
        """写在每个向量行上的标识，用于「不混用不同模型/配置的向量」。"""

        return f"{self.model}#d{self.index_version}#{self.fingerprint}"


def config() -> EmbeddingConfig:
    """集中读取向量检索配置（每次调用都读环境变量，便于运行时开关）。"""

    _load_dotenv()
    env = os.environ

    def _int(key: str, default: int) -> int:
        raw = env.get(ENV[key], "")
        try:
            value = int(str(raw).strip())
        except (TypeError, ValueError):
            return default
        return value if value > 0 else default

    def _float(key: str, default: float) -> float:
        raw = env.get(ENV[key], "")
        try:
            value = float(str(raw).strip())
        except (TypeError, ValueError):
            return default
        return value if value > 0 else default

    query_prefix = (env.get(ENV["query_prefix"], DEFAULT_QUERY_PREFIX) or "").replace("\\n", "\n")
    # .env 会去掉行尾空格；Qwen3-Embedding 的官方格式是 "Query: {text}"。
    if query_prefix.endswith("Query:"):
        query_prefix += " "
    return EmbeddingConfig(
        enabled=_as_bool(env.get(ENV["enabled"]), True),
        base_url=(env.get(ENV["base_url"]) or "").strip().rstrip("/"),
        api_key=(env.get(ENV["api_key"]) or "").strip(),
        model=env.get(ENV["model"]) or "BAAI/bge-small-zh-v1.5",
        requested_dim=_int("dim", 0),
        timeout=_float("timeout", 120.0),
        local_path=env.get(ENV["local_path"]) or str(ROOT / "models" / "bge-small-zh-v1.5"),
        device=(env.get(ENV["device"]) or "cpu").strip() or "cpu",
        batch_size=_int("batch_size", 8),
        query_prefix=query_prefix,
        doc_prefix=(env.get(ENV["doc_prefix"], "") or "").replace("\\n", "\n"),
        max_chars=_int("max_chars", 512),
        auto_rebuild=_as_bool(env.get(ENV["auto_rebuild"]), True),
        fallback_to_bm25=_as_bool(env.get(ENV["fallback_to_bm25"]), True),
        max_scan=_int("max_scan", 200_000),
    )


class EmbeddingUnavailable(RuntimeError):
    """向量能力不可用（依赖缺失 / 模型缺失 / 加载失败）。消息里带修复方法。"""


_LOCK = threading.Lock()
_ENCODER: Optional[object] = None
_ENCODER_KEY = ""


def _offline_env() -> None:
    """在任何 transformers 相关 import 之前，把「联网」这条路彻底关掉。"""

    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
    os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
    os.environ.setdefault("HF_HUB_DISABLE_IMPLICIT_TOKEN", "1")
    os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")


class LocalEncoder:
    """一个本地 sentence-transformers 模型的薄封装（懒加载、进程内单例）。"""

    def __init__(self, cfg: EmbeddingConfig) -> None:
        path = Path(cfg.local_path).expanduser()
        if not path.exists():
            raise EmbeddingUnavailable(
                f"本地模型目录不存在：{path}\n"
                "初始化方法（需要一次性联网，只下载公开模型权重，不含任何内部数据）：\n"
                f"  .venv/bin/python -m comps_agent.embedding download\n"
                "或手动：\n"
                f"  HF_HOME=<临时缓存> .venv/bin/python -c \"from huggingface_hub import snapshot_download;"
                f" snapshot_download('{cfg.model}', local_dir='{path}')\""
            )
        _offline_env()
        try:
            import torch  # noqa: F401  （先 import，便于报错信息更准确）
            from sentence_transformers import SentenceTransformer
        except Exception as exc:  # noqa: BLE001 - 依赖缺失要给出可操作提示
            raise EmbeddingUnavailable(
                "未安装本地向量依赖（torch / sentence-transformers）："
                f"{type(exc).__name__}: {exc}\n"
                "请在项目虚拟环境里安装：\n"
                "  uv pip install --python .venv/bin/python numpy torch sentence-transformers"
            ) from exc

        try:
            try:
                self._model = SentenceTransformer(
                    str(path), device=cfg.device,
                    local_files_only=True, trust_remote_code=False,
                )
            except TypeError:
                # 老版本 sentence-transformers 没有 local_files_only 参数；
                # 此时靠上面的 HF_HUB_OFFLINE 环境变量保证不联网。
                self._model = SentenceTransformer(str(path), device=cfg.device)
        except Exception as exc:  # noqa: BLE001 - 加载失败必须可读
            raise EmbeddingUnavailable(
                f"本地模型加载失败：{path}（{type(exc).__name__}: {exc}）"
            ) from exc

        self._model.eval()
        self.path = str(path)
        self.device = cfg.device
        self.model_name = cfg.model
        self.dimension = self._dimension()

    def _dimension(self) -> int:
        for name in ("get_embedding_dimension", "get_sentence_embedding_dimension"):
            getter = getattr(self._model, name, None)
            if getter is not None:
                value = getter()
                if value:
                    return int(value)
        raise EmbeddingUnavailable("无法确定模型向量维度（sentence-transformers 接口不兼容）")

    def encode(self, texts: Sequence[str], *, batch_size: int = 8,
               prefix: str = "", max_chars: int = 512) -> "object":
        """编码成 L2 归一化后的 float32 矩阵（行数 == len(texts)）。"""

        import numpy as np

        prepared = [prefix + _clip(text, max_chars) for text in texts]
        vectors = self._model.encode(
            prepared,
            batch_size=max(1, int(batch_size)),
            normalize_embeddings=True,
            convert_to_numpy=True,
            show_progress_bar=False,
        )
        array = np.asarray(vectors, dtype="float32")
        if array.ndim == 1:
            array = array.reshape(1, -1)
        return array


class RemoteEncoder:
    """内网 OpenAI 兼容 ``/embeddings`` 网关的薄封装（懒加载、进程内单例）。"""

    def __init__(self, cfg: EmbeddingConfig) -> None:
        if not cfg.base_url:
            raise EmbeddingUnavailable("远程向量模式缺少 KB_EMBEDDING_BASE_URL")
        if not cfg.api_key:
            raise EmbeddingUnavailable(
                "远程向量模式缺少 KB_EMBEDDING_API_KEY（网关需要 Authorization: Bearer <Key>）"
            )
        try:
            import numpy  # noqa: F401  - 远程向量仍用 NumPy 做归一化/检索
        except Exception as exc:  # noqa: BLE001
            raise EmbeddingUnavailable(
                f"未安装 numpy，无法处理网关返回的向量：{type(exc).__name__}: {exc}"
            ) from exc

        self.base_url = cfg.base_url
        self.api_key = cfg.api_key
        self.model_name = cfg.model
        self.model_key = cfg.model_key
        self.timeout = max(1.0, float(cfg.timeout or 120.0))
        self.dimension = int(cfg.requested_dim or 0)
        if self.dimension <= 0:
            self.dimension = self._probe_dimension()

    def _request(self, texts: Sequence[str], timeout: float) -> list[list[float]]:
        payload = {"model": self.model_name, "input": list(texts)}
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        url = f"{self.base_url}/embeddings"
        last_exc: Exception | None = None
        for attempt in range(3):
            req = urllib.request.Request(
                url,
                data=body,
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {self.api_key}",
                },
            )
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                return self._parse(data, len(texts))
            except EmbeddingUnavailable:
                raise
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", "ignore")[:300]
                last_exc = EmbeddingUnavailable(
                    f"向量网关返回 HTTP {exc.code}（{url}）：{detail.strip()}"
                )
                if exc.code in (429, 500, 502, 503, 504) and attempt < 2:
                    time.sleep(2.0 * (attempt + 1))
                    continue
                raise last_exc from None
            except urllib.error.URLError as exc:
                last_exc = exc
                if attempt < 2:
                    time.sleep(2.0 * (attempt + 1))
                    continue
                raise EmbeddingUnavailable(
                    f"连接向量网关失败（{url}）：{type(exc).__name__}: {exc}"
                ) from exc
            except Exception as exc:  # noqa: BLE001 - 响应格式错误也要转成可读错误
                raise EmbeddingUnavailable(
                    f"向量网关响应无法解析（{url}）：{type(exc).__name__}: {exc}"
                ) from exc
        raise EmbeddingUnavailable(f"向量网关请求失败：{last_exc}")

    @staticmethod
    def _parse(data: dict, expected: int) -> list[list[float]]:
        items = data.get("data") if isinstance(data, dict) else None
        if not isinstance(items, list) or len(items) != expected:
            raise EmbeddingUnavailable(
                f"向量网关返回格式异常：期望 {expected} 条向量，实际 "
                f"{len(items) if isinstance(items, list) else '非 data 数组'}"
            )
        ordered: list[list[float] | None] = [None] * expected
        for position, item in enumerate(items):
            if not isinstance(item, dict):
                raise EmbeddingUnavailable("向量网关返回的 data 项不是对象")
            index = item.get("index", position)
            try:
                index = int(index)
            except (TypeError, ValueError):
                index = position
            if not 0 <= index < expected:
                raise EmbeddingUnavailable(f"向量网关返回的 index 越界：{index}")
            vector = item.get("embedding")
            if not isinstance(vector, list) or not vector:
                raise EmbeddingUnavailable(f"第 {index} 条向量为空或格式错误")
            ordered[index] = vector
        if any(vector is None for vector in ordered):
            raise EmbeddingUnavailable("向量网关返回的向量条目不完整")
        return ordered  # type: ignore[return-value]

    def _probe_dimension(self) -> int:
        vectors = self._request(["dimension probe"], timeout=min(self.timeout, 60.0))
        return len(vectors[0])

    def encode(self, texts: Sequence[str], *, batch_size: int = 8,
               prefix: str = "", max_chars: int = 512) -> "object":
        """按批调用网关，返回 L2 归一化后的 float32 矩阵。"""

        import numpy as np

        prepared = [prefix + _clip(text, max_chars) for text in texts]
        if not prepared:
            return np.zeros((0, self.dimension), dtype="float32")
        rows: list[list[float]] = []
        step = max(1, int(batch_size))
        for start in range(0, len(prepared), step):
            rows.extend(self._request(prepared[start:start + step], timeout=self.timeout))
        array = np.asarray(rows, dtype="float32")
        if array.ndim == 1:
            array = array.reshape(1, -1)
        if self.dimension and array.shape[1] != self.dimension:
            raise EmbeddingUnavailable(
                f"向量维度与配置/探测值不一致：返回 {array.shape[1]}，"
                f"期望 {self.dimension}。请检查 KB_EMBEDDING_DIM 或重建向量索引。"
            )
        self.dimension = int(array.shape[1])
        norms = np.linalg.norm(array, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        return (array / norms).astype("float32")


def _clip(text: str, max_chars: int) -> str:
    """过长文本按 head 3/4 + tail 1/4 截断（表格行常在尾部，别整段丢掉）。"""

    text = text or ""
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    head = int(max_chars * 0.75)
    tail = max_chars - head
    return text[:head] + "\n…\n" + (text[-tail:] if tail > 0 else "")


def encoder(cfg: Optional[EmbeddingConfig] = None):
    """取得（并缓存）编码器；不可用时抛 :class:`EmbeddingUnavailable`。"""

    cfg = cfg or config()
    key = (f"gateway|{cfg.base_url}|{cfg.model}|{cfg.requested_dim}"
           if cfg.remote else f"local|{cfg.local_path}|{cfg.device}|{cfg.model}")
    global _ENCODER, _ENCODER_KEY
    with _LOCK:
        if _ENCODER is not None and _ENCODER_KEY == key:
            return _ENCODER
        _ENCODER = RemoteEncoder(cfg) if cfg.remote else LocalEncoder(cfg)
        _ENCODER_KEY = key
        return _ENCODER


def dimension(cfg: Optional[EmbeddingConfig] = None) -> int:
    return encoder(cfg).dimension


def embed_documents(texts: Sequence[str], cfg: Optional[EmbeddingConfig] = None) -> "object":
    cfg = cfg or config()
    return encoder(cfg).encode(list(texts), batch_size=cfg.batch_size,
                               prefix=cfg.doc_prefix, max_chars=cfg.max_chars)


def embed_query(query: str, cfg: Optional[EmbeddingConfig] = None) -> "object":
    cfg = cfg or config()
    return encoder(cfg).encode([query], batch_size=1,
                               prefix=cfg.query_prefix, max_chars=cfg.max_chars)


def available(cfg: Optional[EmbeddingConfig] = None, probe: bool = False) -> tuple[bool, str]:
    """能否用向量检索：(True, "") 或 (False, 可读原因)。不抛异常。

    ``probe=False``（默认）只做廉价检查：开关、模型目录、依赖是否装得上；
    ``probe=True`` 会真正把模型加载起来（慢，但能证明「确实可以推理」）。
    """

    cfg = cfg or config()
    if not cfg.enabled:
        return False, "向量检索已关闭（KB_VECTOR_ENABLED=0）"
    if cfg.remote:
        if not cfg.api_key:
            return False, "远程向量模式缺少 KB_EMBEDDING_API_KEY"
        if not cfg.model:
            return False, "远程向量模式缺少 KB_EMBEDDING_MODEL"
        if not probe:
            import importlib.util

            if importlib.util.find_spec("numpy") is None:
                return False, "当前解释器缺少 numpy，无法处理网关返回的向量"
            return True, ""
        try:
            encoder(cfg)
        except EmbeddingUnavailable as exc:
            return False, str(exc)
        except Exception as exc:  # noqa: BLE001
            return False, f"向量网关不可用：{type(exc).__name__}: {exc}"
        return True, ""
    path = Path(cfg.local_path).expanduser()
    if not path.exists():
        return False, f"本地模型目录不存在：{path}（先执行 python -m comps_agent.embedding download）"
    if not probe:
        import importlib.util

        missing = [name for name in ("numpy", "torch", "sentence_transformers")
                   if importlib.util.find_spec(name) is None]
        if missing:
            import sys

            venv_python = ROOT / ".venv" / "bin" / "python"
            hint = f"当前服务的解释器：{sys.executable}（Python {sys.version.split()[0]}）"
            if venv_python.exists():
                hint += (
                    f"\n项目虚拟环境里已经装好了：{venv_python}"
                    "\n请改用项目 .venv 启动服务（不是重装依赖）："
                    "\n  .venv/bin/python gui.py        # 或双击 启动GUI.command / 启动网页版.command"
                )
            else:
                hint += (
                    "\n先在项目里建虚拟环境再装（不要装进系统 Python）："
                    "\n  uv venv --python 3.12 .venv"
                    "\n  uv pip install --python .venv/bin/python numpy torch sentence-transformers"
                )
            return False, (
                f"当前解释器缺少本地向量依赖：{', '.join(missing)}。\n" + hint
            )
        return True, ""
    try:
        encoder(cfg)
    except EmbeddingUnavailable as exc:
        return False, str(exc)
    except Exception as exc:  # noqa: BLE001
        return False, f"模型加载失败：{type(exc).__name__}: {exc}"
    return True, ""


def to_blob(array: "object") -> bytes:
    import numpy as np

    return np.ascontiguousarray(np.asarray(array, dtype="float32")).tobytes()


def from_blob(blob: bytes, count: int, dim: int) -> "object":
    import numpy as np

    return np.frombuffer(blob, dtype="float32").reshape(count, dim)


def status(cfg: Optional[EmbeddingConfig] = None, probe: bool = False) -> dict:
    """给运维/排查用的向量能力快照（不含任何文档内容）。"""

    import sys

    cfg = cfg or config()
    venv_python = ROOT / ".venv" / "bin" / "python"
    try:
        using_venv = Path(sys.executable).resolve() == venv_python.resolve()
    except OSError:
        using_venv = False
    ok, reason = available(cfg, probe=probe)
    return {
        "provider": "gateway" if cfg.remote else "local",
        "enabled": cfg.enabled,
        "ready": ok,
        "reason": reason,
        "model": cfg.model,
        "model_key": cfg.model_key,
        "base_url": cfg.base_url,
        "local_path": "" if cfg.remote else cfg.local_path,
        "exists": True if cfg.remote else Path(cfg.local_path).expanduser().exists(),
        "device": cfg.device,
        "batch_size": cfg.batch_size,
        "max_chars": cfg.max_chars,
        "query_prefix": cfg.query_prefix,
        "dim": (encoder(cfg).dimension if (ok and probe) else (cfg.requested_dim or None)),
        "index_version": cfg.index_version,
        "auto_rebuild": cfg.auto_rebuild,
        "fallback_to_bm25": cfg.fallback_to_bm25,
        "python": sys.version.split()[0],
        "executable": sys.executable,
        "venv_python": str(venv_python),
        "venv_exists": venv_python.exists(),
        "using_venv": using_venv,
    }


def _download() -> int:
    """一次性把公开模型权重下到本地目录（唯一会联网的动作，需人工执行）。"""

    cfg = config()
    if cfg.remote:
        print("当前使用内网向量网关（KB_EMBEDDING_BASE_URL 已配置），无需下载本地模型。")
        return 0
    target = Path(cfg.local_path).expanduser()
    try:
        from huggingface_hub import snapshot_download
    except Exception as exc:  # noqa: BLE001
        print(f"缺少 huggingface_hub：{exc}\n请先：uv pip install --python .venv/bin/python huggingface_hub")
        return 1
    print(f"下载 {cfg.model} → {target}\n（只下载公开模型权重；文档/查询/向量不会上传）")
    target.parent.mkdir(parents=True, exist_ok=True)
    endpoint = os.environ.get("HF_ENDPOINT", "")
    if endpoint:
        print(f"使用镜像：{endpoint}")
    try:
        path = snapshot_download(
            cfg.model, local_dir=str(target),
            allow_patterns=["*.json", "*.txt", "*.model", "*.safetensors", "*.md"],
        )
    except Exception as exc:  # noqa: BLE001
        print(f"下载失败：{type(exc).__name__}: {exc}")
        print("如直连 huggingface.co 不稳定，可改用镜像："
              "HF_ENDPOINT=https://hf-mirror.com .venv/bin/python -m comps_agent.embedding download")
        return 1
    print(f"完成：{path}")
    return 0


def _main(argv: Optional[list[str]] = None) -> int:
    import sys

    args = list(argv if argv is not None else sys.argv[1:])
    if args and args[0] in ("download", "fetch"):
        return _download()
    info = status()
    print("Embedding 状态")
    for key in ("provider", "enabled", "ready", "reason", "model", "base_url",
                "local_path", "exists", "device", "dim", "max_chars", "index_version"):
        print(f"  {key:<12}{info[key]}")
    print("\n用法：python -m comps_agent.embedding download   # 一次性下载公开模型权重")
    return 0


if __name__ == "__main__":  # pragma: no cover - 手工运维入口
    raise SystemExit(_main())
