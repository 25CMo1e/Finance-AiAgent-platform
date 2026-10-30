"""Windows 侧 OCR HTTP 服务（FastAPI）。

给 Mac 上的 comps agent 远程调用：本地解析失败或解析质量不合格时，才把文件发到这里。

接口
----
GET  /health          引擎是否就绪 + 说明
GET  /version         服务与引擎版本
POST /jobs            提交任务 -> 202 {"job_id": ...}
GET  /jobs/{job_id}   取结果 -> {"status": "queued|running|done|error", ...}

设计取舍
--------
* **异步任务制**：跨网络 + 扫描件 PDF 往往几十秒起，阻塞式请求容易被中间设备掐断。
* **单工作线程**：GPU 只有一块 6GB 显存，串行跑比并发抢显存稳。
* **Bearer token 鉴权**：端口在 Tailscale 网内可见，不能裸奔。

启动：``python -m uvicorn app.main:app --host 0.0.0.0 --port 8766``
"""

from __future__ import annotations

import base64
import binascii
import os
import queue
import threading
import time
import uuid
from typing import Optional

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel

from . import paddlex_fix
from .engines import EngineError, build_engine, sniff_kind

# 多表格单元格错配的上游修复（PaddleX PR #4756，未被合并）。
# 放在所有推理相关的构造之前——补丁必须早于流水线建立。
print(f"[paddlex-fix] {paddlex_fix.apply()}")

SERVICE_VERSION = "0.1.0"
MAX_UPLOAD_MB = int(os.environ.get("COMPS_OCR_MAX_UPLOAD_MB", "80"))
MAX_PAGES = max(0, int(os.environ.get("COMPS_OCR_MAX_PAGES", "0")))
DEFAULT_DPI = int(os.environ.get("COMPS_OCR_DPI", "200"))
JOB_KEEP = 500

_TOKEN = os.environ.get("COMPS_OCR_TOKEN", "").strip()
_ENGINE = build_engine()
_ENGINE_STATE: dict = {"warmed": False}     # 模型是否已加载进显存（见 _warmup）

_JOBS: dict[str, dict] = {}
_JOBS_LOCK = threading.Lock()
_QUEUE: "queue.Queue[str]" = queue.Queue()

app = FastAPI(title="comps-ocr", version=SERVICE_VERSION)


class JobRequest(BaseModel):
    name: str
    data: str                      # base64
    # 用 Optional[...] 而不是 ``int | None``：Pydantic 会在运行时求值注解，
    # 而 ``X | None`` 这种写法在 Python 3.9 上求值会直接抛 TypeError。
    dpi: Optional[int] = None
    max_pages: Optional[int] = None


def _check_token(authorization: Optional[str]) -> None:
    if not _TOKEN:
        return                     # 未配置 token：仅限本机/可信网络调试
    expected = f"Bearer {_TOKEN}"
    if authorization != expected:
        raise HTTPException(status_code=401, detail="token 无效")


def _worker() -> None:
    """单线程串行消费任务队列。"""

    while True:
        job_id = _QUEUE.get()
        try:
            _run_job(job_id)
        except Exception as exc:  # noqa: BLE001 - 工作线程绝不能死
            _update(job_id, status="error", error=f"{type(exc).__name__}: {exc}")
        finally:
            _QUEUE.task_done()
            _trim_jobs()


def _run_job(job_id: str) -> None:
    with _JOBS_LOCK:
        job = dict(_JOBS.get(job_id) or {})
    if not job:
        return
    _update(job_id, status="running")
    started = time.time()

    ok, why = _ENGINE.available()
    if not ok:
        _update(job_id, status="error", error=f"引擎不可用：{why}",
                elapsed=round(time.time() - started, 2))
        return

    try:
        text, meta = _ENGINE.run(job["name"], job["_data"], job["dpi"], job["max_pages"])
    except EngineError as exc:
        _update(job_id, status="error", error=str(exc),
                elapsed=round(time.time() - started, 2))
        return
    except Exception as exc:  # noqa: BLE001
        _update(job_id, status="error", error=f"{type(exc).__name__}: {exc}",
                elapsed=round(time.time() - started, 2))
        return

    _update(job_id, status="done", text=text, pages=meta.get("pages", 0),
            engine=_ENGINE.name, elapsed=round(time.time() - started, 2))


def _update(job_id: str, **fields) -> None:
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if job is not None:
            job.update(fields)


def _trim_jobs() -> None:
    with _JOBS_LOCK:
        if len(_JOBS) <= JOB_KEEP:
            return
        done = sorted((jid for jid, j in _JOBS.items()
                       if j.get("status") in ("done", "error")),
                      key=lambda jid: _JOBS[jid].get("finished_at", 0))
        for jid in done[: max(0, len(_JOBS) - JOB_KEEP)]:
            _JOBS.pop(jid, None)


def _public(job: dict) -> dict:
    """对外视图：不暴露内部字段 ``_data``（原始字节可能几十 MB）。"""

    return {k: v for k, v in job.items() if not k.startswith("_")}


@app.get("/health")
def health() -> dict:
    ok, why = _ENGINE.available()
    return {"ok": ok, "service": SERVICE_VERSION, "engine": _ENGINE.name,
            "engine_version": _ENGINE.version, "note": why,
            "warming": not _ENGINE_STATE["warmed"],
            "disabled_modules": getattr(_ENGINE, "disabled", []),
            "supported": ["pdf", "image"], "max_pages": MAX_PAGES,
            "default_dpi": DEFAULT_DPI}


@app.get("/version")
def version() -> dict:
    return {"service": SERVICE_VERSION, "engine": _ENGINE.name,
            "engine_version": _ENGINE.version}


@app.post("/jobs", status_code=202)
def submit(req: JobRequest, authorization: Optional[str] = Header(default=None)) -> dict:
    _check_token(authorization)

    try:
        data = base64.b64decode(req.data, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(status_code=400, detail="data 不是合法 base64") from exc

    limit = MAX_UPLOAD_MB * 1024 * 1024
    if len(data) > limit:
        raise HTTPException(status_code=413,
                            detail=f"文件超过 {MAX_UPLOAD_MB}MB 上限")

    kind = sniff_kind(req.name, data)
    if kind not in ("pdf", "image"):
        raise HTTPException(status_code=415,
                            detail=f"本服务只做 OCR（pdf / 图片），收到 {kind}")

    job_id = uuid.uuid4().hex
    requested_pages = req.max_pages
    if requested_pages is None:
        page_limit = MAX_PAGES
    elif MAX_PAGES <= 0:
        page_limit = max(0, requested_pages)
    elif requested_pages <= 0:
        page_limit = MAX_PAGES
    else:
        page_limit = min(requested_pages, MAX_PAGES)
    with _JOBS_LOCK:
        _JOBS[job_id] = {
            "job_id": job_id, "status": "queued", "name": req.name, "kind": kind,
            "bytes": len(data), "dpi": req.dpi or DEFAULT_DPI,
            "max_pages": page_limit,
            "created_at": time.time(), "_data": data,
        }
    _QUEUE.put(job_id)
    return {"job_id": job_id, "status": "queued", "queue_len": _QUEUE.qsize()}


@app.get("/jobs/{job_id}")
def get_job(job_id: str, authorization: Optional[str] = Header(default=None)) -> dict:
    _check_token(authorization)
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="任务不存在或已过期")
        view = _public(job)
    if view.get("status") in ("done", "error"):
        view.setdefault("finished_at", view.get("created_at"))
    return view


def _warmup() -> None:
    """提前把模型权重加载进显存。

    不做这一步，第一次 ``/health`` 或第一个任务要等模型初始化完（几十秒），
    容易让调用方误判成"服务没起来"。
    """

    try:
        ok, why = _ENGINE.available()
        print(f"[warmup] engine={_ENGINE.name} ok={ok} {why}".rstrip())
    except Exception as exc:  # noqa: BLE001 - 预热失败不能让服务起不来
        print(f"[warmup] 失败：{type(exc).__name__}: {exc}")
    finally:
        _ENGINE_STATE["warmed"] = True


threading.Thread(target=_warmup, name="ocr-warmup", daemon=True).start()
threading.Thread(target=_worker, name="ocr-worker", daemon=True).start()
