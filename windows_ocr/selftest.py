"""对本机 OCR 服务做一次端到端自测：提交文件 → 轮询 → 打印结果。

用法：
    python selftest.py <文件路径> [--url http://127.0.0.1:8766] [--token devtoken123]

只用标准库，既能在 Windows 本机验证服务，也能提前验证 Mac 侧客户端的协议是否对得上。
"""

from __future__ import annotations

import argparse
import base64
import json
import time
import urllib.error
import urllib.request
from pathlib import Path


def _call(url: str, method: str, token: str, payload: dict | None = None) -> dict:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=600) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "ignore")
        raise SystemExit(f"HTTP {exc.code} {url}\n{body}") from exc


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("path")
    parser.add_argument("--url", default="http://127.0.0.1:8766")
    parser.add_argument("--token", default="")
    parser.add_argument("--dpi", type=int, default=200)
    args = parser.parse_args()

    base = args.url.rstrip("/")
    print("health:", json.dumps(_call(f"{base}/health", "GET", args.token),
                                ensure_ascii=False))

    file_path = Path(args.path)
    raw = file_path.read_bytes()
    print(f"提交 {file_path.name}（{len(raw) / 1024:.0f} KB）…")
    job = _call(f"{base}/jobs", "POST", args.token, {
        "name": file_path.name,
        "data": base64.b64encode(raw).decode("ascii"),
        "dpi": args.dpi,
    })
    job_id = job["job_id"]

    started = time.time()
    status = "queued"
    while time.time() - started < 900:
        time.sleep(2)
        view = _call(f"{base}/jobs/{job_id}", "GET", args.token)
        if view.get("status") != status:
            status = view.get("status")
            print(f"[{time.time() - started:5.1f}s] {status}")
        if status in ("done", "error"):
            break

    if status != "done":
        print("失败：", json.dumps(view, ensure_ascii=False)[:800])
        return 1

    text = view.get("text") or ""
    print(f"\n完成：{view.get('pages')} 页 / {len(text)} 字符 / "
          f"{view.get('elapsed')}s / 引擎 {view.get('engine')}")
    print("---- 正文前 500 字 ----")
    print(text[:500])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
