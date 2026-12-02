"""PaddleOCR-VL 内网网关端到端测试：协议、缓存与知识库入库。

用 127.0.0.1 上的假网关跑真实 HTTP，不依赖 VPN、GPU 或外部服务。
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

TOKEN = "ocr-gateway-token"
OCR_TEXT = GOOD_ZH * 4
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk"
    "YPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)


class _Gateway(BaseHTTPRequestHandler):
    seen: list[dict] = []

    def log_message(self, *_args) -> None:
        pass

    def _send(self, code: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        payload = json.loads(self.rfile.read(length).decode("utf-8"))
        self.seen.append({
            "path": self.path,
            "auth": self.headers.get("Authorization"),
            "payload": payload,
        })
        if self.path != "/v1/chat/completions":
            self._send(404, {"error": "not found"})
            return
        if self.headers.get("Authorization") != f"Bearer {TOKEN}":
            self._send(401, {"error": "unauthorized"})
            return
        self._send(200, {"choices": [{"message": {
            "role": "assistant", "content": OCR_TEXT,
        }}]})


class TestPaddleOcrGateway(unittest.TestCase):
    def setUp(self) -> None:
        _Gateway.seen = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Gateway)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.tmp = Path(tempfile.mkdtemp(prefix="ocr-gateway-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.cfg = {
            "url": f"http://127.0.0.1:{self.server.server_port}/v1",
            "token": TOKEN,
            "provider": "gateway",
            "model": "PaddleOCR-VL-15-wZUI",
            "prompt": "OCR:",
            "max_tokens": 4096,
            "timeout": 30.0,
            "dpi": 200,
            "max_pages": 0,
            "cache": self.tmp / "cache",
            "allow_public": False,
        }

    def test_client_speaks_the_gateway_protocol(self) -> None:
        with mock.patch.object(ocr, "_config", return_value=self.cfg):
            result = ocr.ocr_bytes("scan.png", PNG)

        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.pages, 1)
        self.assertEqual(result.text, OCR_TEXT)
        self.assertEqual(result.engine, "paddleocr-vl:PaddleOCR-VL-15-wZUI")

        sent = _Gateway.seen[-1]
        self.assertEqual(sent["path"], "/v1/chat/completions")
        self.assertEqual(sent["auth"], f"Bearer {TOKEN}")
        self.assertEqual(sent["payload"]["model"], "PaddleOCR-VL-15-wZUI")
        content = sent["payload"]["messages"][0]["content"]
        self.assertTrue(content[0]["image_url"]["url"].startswith(
            "data:image/png;base64,"))

    def test_second_call_is_served_from_cache(self) -> None:
        with mock.patch.object(ocr, "_config", return_value=self.cfg):
            first = ocr.ocr_bytes("scan.png", PNG)
            before = len(_Gateway.seen)
            second = ocr.ocr_bytes("scan.png", PNG)

        self.assertTrue(first.ok, first.error)
        self.assertTrue(second.cached)
        self.assertEqual(second.text, first.text)
        self.assertEqual(len(_Gateway.seen), before, "缓存命中时不应再次请求网关")

    def test_kb_ingests_a_file_rescued_by_ocr(self) -> None:
        path = self.tmp / "scanned.pdf"
        path.write_bytes(fake_glyph_pdf(garbage_text(600)))
        kb_dir = self.tmp / "kb"

        with mock.patch.object(ocr, "_config", return_value=self.cfg), \
                mock.patch.object(ocr, "_iter_pdf_pages", return_value=iter([PNG])):
            stats = kb.index([str(path)], kb_dir=kb_dir, vectors=False)
            doc = documents.read_document(path)

        self.assertEqual(stats["low_quality"], 0, "OCR 救回来的文件不该再算低质量")
        self.assertGreater(stats["chunks"], 0, "OCR 文本应被切成块")
        self.assertTrue(kb.search("毛利率", kb_dir=kb_dir, retrieval="bm25")["hits"])

        self.assertTrue(doc.ok)
        self.assertEqual(doc.kind, "ocr")
        self.assertIn("paddleocr-vl", doc.note)


if __name__ == "__main__":
    unittest.main()
