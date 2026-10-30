"""用真实 HTTP 跑通 Mac → OCR 服务这条链路（服务端是本地起的假服务）。

单元测试里的打桩只能证明「逻辑对」，证明不了「HTTP 协议对」：请求体形状、鉴权头、
轮询节奏、缓存命中，这些都得真的收发一遍才算数。这里在 127.0.0.1 上起一个只讲协议
的最小服务（纯标准库），发真实请求过去——不依赖 Windows、不依赖 Tailscale。
"""

from __future__ import annotations

import base64
import json
import shutil
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from comps_agent import documents, kb, ocr
from tests.test_kb_quality import GOOD_ZH, fake_glyph_pdf, garbage_text

TOKEN = "testtoken"


class _Handler(BaseHTTPRequestHandler):
    """只实现协议里用到的三个路由，并把收到的请求记下来供断言。"""

    jobs: dict[str, int] = {}
    seen: list[dict] = []

    def log_message(self, *_args) -> None:      # 别把测试输出弄脏
        pass

    def _send(self, code: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        if self.headers.get("Authorization") != f"Bearer {TOKEN}":
            self._send(401, {"detail": "token 无效"})
            return False
        return True

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 的命名约定
        if not self._authorized():
            return
        if self.path == "/health":
            self._send(200, {"ok": True, "service": "0.1.0", "engine": "pp-structure-v3",
                             "engine_version": "3.7.0", "note": ""})
            return
        if self.path.startswith("/jobs/"):
            job_id = self.path.rsplit("/", 1)[-1]
            count = self.jobs.get(job_id, 0) + 1
            self.jobs[job_id] = count
            if count < 2:                       # 第一次故意报 running，验证轮询
                self._send(200, {"job_id": job_id, "status": "running"})
            else:
                self._send(200, {"job_id": job_id, "status": "done", "pages": 2,
                                 "text": GOOD_ZH * 4, "engine": "pp-structure-v3",
                                 "elapsed": 1.23})
            return
        self._send(404, {"detail": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        payload = json.loads(self.rfile.read(length).decode("utf-8"))
        self.seen.append({"path": self.path, "auth": self.headers.get("Authorization"),
                          "name": payload.get("name"), "dpi": payload.get("dpi"),
                          "max_pages": payload.get("max_pages"),
                          "bytes": len(base64.b64decode(payload.get("data") or ""))})
        if not self._authorized():
            return
        self._send(202, {"job_id": "job-1", "status": "queued", "queue_len": 0})


class TestOcrOverHttp(unittest.TestCase):
    def setUp(self) -> None:
        _Handler.jobs, _Handler.seen = {}, []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)   # 先注册的后执行：shutdown 完再关 socket
        self.addCleanup(self.server.shutdown)

        self.tmp = Path(tempfile.mkdtemp(prefix="ocr-http-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.cfg = {
            "url": f"http://127.0.0.1:{self.server.server_port}",
            "token": TOKEN, "timeout": 30.0, "dpi": 200, "max_pages": 50,
            "cache": self.tmp / "cache", "allow_public": False,
        }

    def test_client_speaks_the_protocol(self) -> None:
        """提交体、鉴权头、轮询到 done、拿回正文——真实收发一遍。"""

        data = b"%PDF-1.4 fake scanned pdf"
        with mock.patch.object(ocr, "_config", return_value=self.cfg):
            result = ocr.ocr_bytes("scan.pdf", data)

        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.engine, "pp-structure-v3")
        self.assertEqual(result.pages, 2)
        self.assertEqual(result.text, GOOD_ZH * 4)

        sent = _Handler.seen[-1]
        self.assertEqual(sent["path"], "/jobs")
        self.assertEqual(sent["auth"], f"Bearer {TOKEN}")
        self.assertEqual(sent["name"], "scan.pdf")
        self.assertEqual(sent["dpi"], 200)
        self.assertEqual(sent["max_pages"], 50)
        self.assertEqual(sent["bytes"], len(data), "服务端应收到完整的原始字节")
        self.assertGreaterEqual(_Handler.jobs.get("job-1", 0), 2, "应至少轮询两次")

    def test_unlimited_request_has_no_deadline(self) -> None:
        """无限模式要完整发送 0，并且 timeout=0 不能立刻判超时。"""

        cfg = dict(self.cfg, timeout=0, max_pages=0)
        with mock.patch.object(ocr, "_config", return_value=cfg):
            result = ocr.ocr_bytes("long-scan.pdf", b"%PDF-1.4 long")
        self.assertTrue(result.ok, result.error)
        self.assertEqual(_Handler.seen[-1]["max_pages"], 0)

    def test_second_call_served_from_cache(self) -> None:
        """同一份文件重入库不该再占用一次远程 GPU。"""

        data = b"%PDF-1.4 fake scanned pdf"
        with mock.patch.object(ocr, "_config", return_value=self.cfg):
            first = ocr.ocr_bytes("scan.pdf", data)
            before = len(_Handler.seen)
            second = ocr.ocr_bytes("scan.pdf", data)
        self.assertTrue(first.ok)
        self.assertTrue(second.cached)
        self.assertEqual(second.text, first.text)
        self.assertEqual(len(_Handler.seen), before, "缓存命中时不应再发提交请求")

    def test_kb_ingests_a_file_rescued_by_ocr(self) -> None:
        """端到端：本地读不出的扫描件，经远程 OCR 之后正常入库。"""

        path = self.tmp / "scanned.pdf"
        path.write_bytes(fake_glyph_pdf(garbage_text(600)))
        kb_dir = self.tmp / "kb"

        with mock.patch.object(ocr, "_config", return_value=self.cfg):
            stats = kb.index([str(path)], kb_dir=kb_dir, vectors=False)
            doc = documents.read_document(path)     # 必须留在 patch 作用域内

        self.assertEqual(stats["low_quality"], 0, "OCR 救回来的文件不该再算低质量")
        self.assertGreater(stats["chunks"], 0, "OCR 文本应被切成块")
        self.assertTrue(kb.search("毛利率", kb_dir=kb_dir, retrieval="bm25")["hits"])

        self.assertTrue(doc.ok)
        self.assertEqual(doc.kind, "ocr")
        self.assertIn("pp-structure-v3", doc.note)


if __name__ == "__main__":
    unittest.main()
