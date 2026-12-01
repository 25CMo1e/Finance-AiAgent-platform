"""内网 OpenAI 兼容网关：对话 / Embedding / PaddleOCR-VL 协议测试。

用 127.0.0.1 上的假网关跑真实 HTTP，验证请求体、鉴权头、批处理、缓存与
返回解析，不依赖 VPN 或任何外部服务。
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

from comps_agent import embedding, llm, ocr

TOKEN = "gateway-token"
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk"
    "YPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)
OCR_TEXT = "| 项目 | 金额 |\\n| --- | --- |\\n| 收入 | 12 亿 |"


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

    def do_GET(self) -> None:  # noqa: N802
        self.seen.append({"path": self.path, "auth": self.headers.get("Authorization")})
        if self.path == "/v1/models":
            self._send(200, {"data": [
                {"id": "Qwen3.8-Flash-Next-bQzB"},
                {"id": "Qwen3-Embedding-8B-o9w2"},
                {"id": "PaddleOCR-VL-15-wZUI"},
            ]})
            return
        self._send(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        payload = json.loads(self.rfile.read(length).decode("utf-8"))
        self.seen.append({
            "path": self.path,
            "auth": self.headers.get("Authorization"),
            "payload": payload,
        })
        if self.path == "/v1/embeddings":
            texts = payload.get("input") or []
            data = []
            for index, text in enumerate(texts):
                seed = float(len(text) % 7 + 1)
                data.append({"index": index, "embedding": [seed, 1.0, 0.0, 2.0]})
            self._send(200, {"object": "list", "data": data,
                             "model": payload.get("model")})
            return
        if self.path == "/v1/chat/completions":
            model = str(payload.get("model") or "")
            if "PaddleOCR" in model:
                content = OCR_TEXT
            else:
                content = "你好，我是 Qwen。"
            self._send(200, {"choices": [{"message": {"role": "assistant",
                                                      "content": content}}]})
            return
        self._send(404, {"error": "not found"})


class GatewayCase(unittest.TestCase):
    def setUp(self) -> None:
        _Gateway.seen = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Gateway)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_port}/v1"
        self.tmp = Path(tempfile.mkdtemp(prefix="gateway-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def embedding_config(self, **overrides) -> embedding.EmbeddingConfig:
        values = dict(
            enabled=True,
            model="Qwen3-Embedding-8B-o9w2",
            local_path="",
            device="cpu",
            batch_size=2,
            query_prefix="Instruct: 检索\nQuery: ",
            doc_prefix="",
            max_chars=900,
            auto_rebuild=True,
            fallback_to_bm25=True,
            max_scan=200_000,
            base_url=self.base,
            api_key=TOKEN,
            timeout=10.0,
        )
        values.update(overrides)
        return embedding.EmbeddingConfig(**values)

    def ocr_config(self, **overrides) -> dict:
        values = {
            "url": self.base,
            "token": TOKEN,
            "provider": "gateway",
            "model": "PaddleOCR-VL-15-wZUI",
            "prompt": "识别文字",
            "max_tokens": 2048,
            "timeout": 30.0,
            "dpi": 200,
            "max_pages": 0,
            "cache": self.tmp / "ocr-cache",
            "allow_public": False,
        }
        values.update(overrides)
        return values


class TestChatGateway(GatewayCase):
    def test_chat_uses_gateway_model_and_bearer_key(self) -> None:
        env = {
            "DEEPSEEK_API_KEY": TOKEN,
            "DEEPSEEK_BASE_URL": self.base,
            "DEEPSEEK_MODEL": "Qwen3.8-Flash-Next-bQzB",
            "KB_LLM_MODEL": "Qwen3.8-Flash-Next-bQzB",
        }
        with mock.patch.dict("os.environ", env):
            text = llm._chat([{"role": "user", "content": "你好"}])  # noqa: SLF001

        self.assertEqual(text, "你好，我是 Qwen。")
        request = _Gateway.seen[-1]
        self.assertEqual(request["path"], "/v1/chat/completions")
        self.assertEqual(request["auth"], f"Bearer {TOKEN}")
        self.assertEqual(request["payload"]["model"], "Qwen3.8-Flash-Next-bQzB")

    def test_internal_gateway_passes_egress_check(self) -> None:
        allowed, why = llm.internal_egress_allowed(self.base)
        self.assertTrue(allowed, why)


class TestEmbeddingGateway(GatewayCase):
    def test_batches_and_normalizes_vectors(self) -> None:
        cfg = self.embedding_config()
        matrix = embedding.embed_documents(["一", "二", "三"], cfg)

        self.assertEqual(matrix.shape, (3, 4))
        norms = (matrix ** 2).sum(axis=1) ** 0.5
        for value in norms:
            self.assertAlmostEqual(float(value), 1.0, places=5)
        calls = [item for item in _Gateway.seen if item["path"] == "/v1/embeddings"
                 and item["payload"].get("input") != ["dimension probe"]]
        self.assertEqual(len(calls), 2, "batch_size=2 时 3 条文本应分两次请求")
        self.assertEqual([len(call["payload"]["input"]) for call in calls], [2, 1])
        self.assertEqual(calls[0]["auth"], f"Bearer {TOKEN}")
        self.assertEqual(calls[0]["payload"]["model"], "Qwen3-Embedding-8B-o9w2")

    def test_query_prefix_and_dimension_probe(self) -> None:
        cfg = self.embedding_config()
        vector = embedding.embed_query("毛利率", cfg)
        self.assertEqual(vector.shape, (1, 4))

        calls = [item for item in _Gateway.seen if item["path"] == "/v1/embeddings"]
        self.assertEqual(calls[0]["payload"]["input"], ["dimension probe"])
        self.assertEqual(calls[-1]["payload"]["input"], ["Instruct: 检索\nQuery: 毛利率"])
        self.assertTrue(embedding.available(cfg, probe=True)[0])
        self.assertEqual(embedding.status(cfg, probe=True)["provider"], "gateway")

    def test_bad_gateway_reports_actionable_error(self) -> None:
        cfg = self.embedding_config(base_url=f"{self.base}/missing")
        ok, reason = embedding.available(cfg, probe=True)
        self.assertFalse(ok)
        self.assertIn("HTTP 404", reason)


class TestOcrGateway(GatewayCase):
    def _call(self, name: str, data: bytes, **cfg_overrides):
        cfg = self.ocr_config(**cfg_overrides)
        with mock.patch.object(ocr, "_config", return_value=cfg):
            return ocr.ocr_bytes(name, data)

    def test_image_uses_chat_completions_with_data_url(self) -> None:
        result = self._call("page.png", PNG)
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.pages, 1)
        self.assertIn("paddleocr-vl", result.engine)
        request = _Gateway.seen[-1]
        self.assertEqual(request["path"], "/v1/chat/completions")
        self.assertEqual(request["payload"]["model"], "PaddleOCR-VL-15-wZUI")
        content = request["payload"]["messages"][0]["content"]
        self.assertTrue(content[0]["image_url"]["url"].startswith(
            "data:image/png;base64,"))

    def test_pdf_pages_are_rendered_and_joined(self) -> None:
        with mock.patch.object(ocr, "_iter_pdf_pages", return_value=iter([PNG, PNG])):
            result = self._call("scan.pdf", b"%PDF-1.4 fake")
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.pages, 2)
        self.assertIn("<!-- page 1 -->", result.text)
        self.assertIn("<!-- page 2 -->", result.text)

    def test_real_pdf_is_rendered_to_png(self) -> None:
        try:
            import pymupdf
        except ImportError:
            self.skipTest("未安装 PyMuPDF")
        doc = pymupdf.open()
        for index in range(2):
            page = doc.new_page()
            page.insert_text((72, 72), f"page {index + 1}")
        pdf = doc.tobytes()
        doc.close()

        pages = ocr._pdf_pages(pdf, 120, 0)  # noqa: SLF001
        self.assertEqual(len(pages), 2)
        self.assertTrue(all(page.startswith(b"\x89PNG\r\n\x1a\n") for page in pages))

    def test_result_is_cached_after_first_call(self) -> None:
        first = self._call("page.png", PNG)
        before = len(_Gateway.seen)
        second = self._call("page.png", PNG)
        self.assertTrue(first.ok, first.error)
        self.assertTrue(second.ok, second.error)
        self.assertTrue(second.cached)
        self.assertEqual(len(_Gateway.seen), before)

    def test_health_and_signature_are_gateway_aware(self) -> None:
        cfg = self.ocr_config()
        with mock.patch.object(ocr, "_config", return_value=cfg):
            info = ocr.health()
            sig = ocr.signature()
        self.assertTrue(info["ok"], info)
        self.assertEqual(info["engine"], "paddleocr-vl")
        self.assertIn("PaddleOCR-VL-15-wZUI", sig)


if __name__ == "__main__":
    unittest.main()
