"""本地 Embedding 层：中文检索向量化，**全程本地推理，不走任何公网服务**。

设计要点（对应 KB_DESIGN.md 的 P3）：

1. **纯本地**：模型权重来自本地目录（``KB_EMBEDDING_LOCAL_PATH``），加载时强制
   ``local_files_only=True`` + ``HF_HUB_OFFLINE=1``，既不会联网校验版本，也不会把
   ``trust_remote_code`` 打开执行远程代码。文档正文、查询、向量都不会离开本机。
2. **配置集中**：所有可调参数（模型、路径、batch、设备、查询前缀、超时上限）
   都在本模块的 :func:`config` 里读取，业务代码不散落魔法值。
3. **零硬依赖**：本模块只在真正用到向量时 import ``torch`` / ``sentence_transformers``；
   BM25 路径（``kb.py``）在没有这些依赖的 Python 下依然可以 import 和运行。
4. **可诊断**：模型缺失/依赖缺失/加载失败都抛 :class:`EmbeddingUnavailable`，
   附带「怎么修」的中文提示；调用方据此明确降级，不静默假装成功。

环境变量（也可写在项目根目录 .env 里）：

    KB_VECTOR_ENABLED           1/0  是否启用向量检索（默认 1）
    KB_EMBEDDING_MODEL          模型名（默认 BAAI/bge-small-zh-v1.5，仅作标识/记录）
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
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Sequence

ROOT = Path(__file__).resolve().parent.parent

# bge-small-zh-v1.5 官方建议：查询加指令前缀，文档不加。
DEFAULT_QUERY_PREFIX = "为这个句子生成表示以用于检索相关文章："

ENV = {
    "enabled": "KB_VECTOR_ENABLED",
    "model": "KB_EMBEDDING_MODEL",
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
    index_version: int = VECTOR_INDEX_VERSION

    @property
    def fingerprint(self) -> str:
        """文档侧向量语义指纹：配置变了 → 旧向量作废、安全重建。

        只包含影响「文档向量含义」的项；查询前缀只作用于查询，不参与。
        """

        raw = "|".join([
            self.model, self.device, self.doc_prefix,
            str(self.max_chars), str(self.index_version),
        ])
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

    return EmbeddingConfig(
        enabled=_as_bool(env.get(ENV["enabled"]), True),
        model=env.get(ENV["model"]) or "BAAI/bge-small-zh-v1.5",
        local_path=env.get(ENV["local_path"]) or str(ROOT / "models" / "bge-small-zh-v1.5"),
        device=(env.get(ENV["device"]) or "cpu").strip() or "cpu",
        batch_size=_int("batch_size", 8),
        query_prefix=env.get(ENV["query_prefix"], DEFAULT_QUERY_PREFIX),
        doc_prefix=env.get(ENV["doc_prefix"], ""),
        max_chars=_int("max_chars", 512),
        auto_rebuild=_as_bool(env.get(ENV["auto_rebuild"]), True),
        fallback_to_bm25=_as_bool(env.get(ENV["fallback_to_bm25"]), True),
        max_scan=_int("max_scan", 200_000),
    )


class EmbeddingUnavailable(RuntimeError):
    """向量能力不可用（依赖缺失 / 模型缺失 / 加载失败）。消息里带修复方法。"""


_LOCK = threading.Lock()
_ENCODER: Optional["LocalEncoder"] = None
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


def _clip(text: str, max_chars: int) -> str:
    """过长文本按 head 3/4 + tail 1/4 截断（表格行常在尾部，别整段丢掉）。"""

    text = text or ""
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    head = int(max_chars * 0.75)
    tail = max_chars - head
    return text[:head] + "\n…\n" + (text[-tail:] if tail > 0 else "")


def encoder(cfg: Optional[EmbeddingConfig] = None) -> LocalEncoder:
    """取得（并缓存）本地编码器；不可用时抛 :class:`EmbeddingUnavailable`。"""

    cfg = cfg or config()
    key = f"{cfg.local_path}|{cfg.device}|{cfg.model}"
    global _ENCODER, _ENCODER_KEY
    with _LOCK:
        if _ENCODER is not None and _ENCODER_KEY == key:
            return _ENCODER
        _ENCODER = LocalEncoder(cfg)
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
        "enabled": cfg.enabled,
        "ready": ok,
        "reason": reason,
        "model": cfg.model,
        "model_key": cfg.model_key,
        "local_path": cfg.local_path,
        "exists": Path(cfg.local_path).expanduser().exists(),
        "device": cfg.device,
        "batch_size": cfg.batch_size,
        "max_chars": cfg.max_chars,
        "query_prefix": cfg.query_prefix,
        "dim": (encoder(cfg).dimension if (ok and probe) else None),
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
    print("本地 Embedding 状态")
    for key in ("enabled", "ready", "reason", "model", "local_path", "exists",
                "device", "dim", "max_chars", "index_version"):
        print(f"  {key:<12}{info[key]}")
    print("\n用法：python -m comps_agent.embedding download   # 一次性下载公开模型权重")
    return 0


if __name__ == "__main__":  # pragma: no cover - 手工运维入口
    raise SystemExit(_main())
