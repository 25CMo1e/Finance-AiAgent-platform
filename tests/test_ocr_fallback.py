"""远程 OCR 兜底：只在本地解析失手时启用，失败也绝不能拖垮主流程。

真实场景：扫描件 / 子集字体 PDF 本地抽不出可用文字，交给 Windows 上的
PP-StructureV3 服务再试一次。这里全部打桩，不发任何真实网络请求。
"""

from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from comps_agent import documents, ocr
from tests.test_kb_quality import GOOD_ZH, fake_glyph_pdf, garbage_text


def _good_result(pages: int = 2) -> ocr.OcrResult:
    return ocr.OcrResult(text=GOOD_ZH * 4, pages=pages, engine="pp-structure-v3",
                         elapsed=1.5)


class TestOcrFallback(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="ocr-fallback-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _garbled_pdf(self) -> Path:
        path = self.tmp / "scanned.pdf"
        path.write_bytes(fake_glyph_pdf(garbage_text(600)))
        return path

    def test_healthy_file_never_calls_ocr(self) -> None:
        """本地能读的文件不该白白占用远程 GPU。"""

        path = self.tmp / "ok.md"
        path.write_text(GOOD_ZH, encoding="utf-8")
        with mock.patch.object(ocr, "ocr_bytes") as call:
            doc = documents.read_document(path)
        self.assertTrue(doc.ok)
        self.assertEqual(doc.kind, "md")
        call.assert_not_called()

    def test_garbled_pdf_is_rescued_by_ocr(self) -> None:
        """本地抽出乱码 → 远程 OCR 救回来，且标注来源是 OCR。"""

        path = self._garbled_pdf()
        with mock.patch.object(ocr, "enabled", return_value=True), \
                mock.patch.object(ocr, "supports", return_value=True), \
                mock.patch.object(ocr, "ocr_bytes", return_value=_good_result()):
            doc = documents.read_document(path)
        self.assertTrue(doc.ok, doc.note)
        self.assertEqual(doc.kind, "ocr")
        self.assertIn("OCR 兜底", doc.note)
        self.assertIn("2 页", doc.note)
        self.assertTrue(documents.text_quality(doc.text)["readable"])

    def test_ocr_result_that_is_still_garbage_is_rejected(self) -> None:
        """OCR 自己也吐乱码时不能照单全收——质量门槛对两边一视同仁。"""

        path = self._garbled_pdf()
        bad = ocr.OcrResult(text=garbage_text(600), pages=1, engine="pp-structure-v3")
        with mock.patch.object(ocr, "enabled", return_value=True), \
                mock.patch.object(ocr, "supports", return_value=True), \
                mock.patch.object(ocr, "ocr_bytes", return_value=bad):
            doc = documents.read_document(path)
        self.assertFalse(doc.ok)
        self.assertIn("OCR 结果仍不合格", doc.note)

    def test_ocr_failure_is_reported_not_raised(self) -> None:
        """服务没开 / 超时：结论写进 note，但绝不抛异常。"""

        path = self._garbled_pdf()
        failure = ocr.OcrResult(error="提交失败 ConnectionRefusedError: [Errno 61]")
        with mock.patch.object(ocr, "enabled", return_value=True), \
                mock.patch.object(ocr, "supports", return_value=True), \
                mock.patch.object(ocr, "ocr_bytes", return_value=failure):
            doc = documents.read_document(path)
        self.assertFalse(doc.ok)
        self.assertIn("OCR 兜底不可用", doc.note)
        self.assertIn("pypdf", doc.note)

    def test_disabled_ocr_keeps_previous_behaviour(self) -> None:
        """没配 OCR 时，行为与改造前一致：note 里不会多出兜底字样。"""

        path = self._garbled_pdf()
        with mock.patch.object(ocr, "enabled", return_value=False):
            doc = documents.read_document(path)
        self.assertFalse(doc.ok)
        self.assertNotIn("OCR 兜底", doc.note)
        self.assertIn("pypdf", doc.note)

    def test_unsupported_kind_is_not_shipped(self) -> None:
        """.doc / .zip 这类服务不处理的格式，不该白跑一趟网络。"""

        path = self.tmp / "legacy.doc"
        path.write_bytes(b"\xd0\xcf\x11\xe0" + b"\x00" * 400)
        with mock.patch.object(ocr, "enabled", return_value=True), \
                mock.patch.object(ocr, "ocr_bytes") as call:
            doc = documents.read_document(path)
        self.assertFalse(doc.ok)
        call.assert_not_called()


class TestTimeoutBudget(unittest.TestCase):
    """默认预算必须跟页数上限走。

    真实事故：固定 300 秒配 50 页的上限，按实测约 6 秒/页，50 页光推理就要 300 秒，
    再加 23MB 上传必然超时——43 页的增资协议就是这么报"远程 OCR 不可用"的。
    """

    def test_budget_scales_with_page_cap(self) -> None:
        self.assertGreater(ocr._budget_for(50), ocr._budget_for(5))

    def test_budget_covers_measured_per_page_cost(self) -> None:
        for pages in (10, 50, 200):
            self.assertGreaterEqual(ocr._budget_for(pages), pages * 6.0,
                                    f"{pages} 页的预算连实测推理耗时都不够")

    def test_has_a_floor_for_tiny_documents(self) -> None:
        self.assertGreaterEqual(ocr._budget_for(1), 300.0)


class TestUnlimitedPagesByDefault(unittest.TestCase):
    """知识库入库不该默认截断长文档。

    ``COMPS_OCR_MAX_PAGES=0`` 表示不设页数上限；不配置时也用 0。
    正数仍然保留为运维主动限流的手段，不能把已有配置语义改掉。
    """

    def _config(self, page_value: str | None, timeout_value: str = "") -> dict:
        values = {"COMPS_OCR_TIMEOUT": timeout_value}
        with mock.patch.dict(os.environ, values, clear=False), \
                mock.patch.object(ocr.llm, "_load_dotenv", return_value=None):
            if page_value is None:
                os.environ.pop("COMPS_OCR_MAX_PAGES", None)
            else:
                os.environ["COMPS_OCR_MAX_PAGES"] = page_value
            return ocr._config()

    def test_no_page_cap_when_unset(self) -> None:
        cfg = self._config(None)
        self.assertEqual(cfg["max_pages"], 0)
        self.assertEqual(cfg["timeout"], 0, "不限页时默认也不该留下固定总超时")

    def test_explicit_zero_means_unlimited(self) -> None:
        self.assertEqual(self._config("0")["max_pages"], 0)
        self.assertEqual(ocr._budget_for(0), 0)

    def test_positive_page_cap_remains_supported(self) -> None:
        cfg = self._config("80")
        self.assertEqual(cfg["max_pages"], 80)
        self.assertGreater(cfg["timeout"], 0)


class TestSignatureStability(unittest.TestCase):
    """解析器指纹不能随「Windows 在不在线」抖动。

    真实风险：Windows 关机 → 指纹变化 → kb.index 把整库判为需重解析 → 重解析会先删
    旧分块，而此刻服务不可达 → 那些靠 OCR 才入库的文件被写成 0 块，内容就丢了。
    """

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="ocr-sig-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.cfg = {
            "url": "http://100.64.0.7:8766", "token": "t", "timeout": 5.0,
            "dpi": 200, "max_pages": 10, "cache": self.tmp / "cache",
            "allow_public": False,
        }

    def _sig(self, health_result: dict) -> str:
        with mock.patch.object(ocr, "_config", return_value=self.cfg), \
                mock.patch.object(ocr, "health", return_value=health_result):
            return ocr.signature(max_age=0.0)

    def test_reachable_records_the_engine(self) -> None:
        value = self._sig({"ok": True, "engine": "pp-structure-v3",
                           "engine_version": "3.7.0"})
        self.assertEqual(value, "ocr:pp-structure-v3@3.7.0")

    def test_outage_keeps_the_previous_value(self) -> None:
        first = self._sig({"ok": True, "engine": "pp-structure-v3",
                           "engine_version": "3.7.0"})
        down = self._sig({"ok": False, "note": "connection refused"})
        self.assertEqual(down, first, "关机不该让指纹发生变化")

    def test_outage_without_history_is_stable(self) -> None:
        value = self._sig({"ok": False, "note": "connection refused"})
        self.assertEqual(value, "ocr:on")
        self.assertNotIn("unreachable", value)

    def test_engine_upgrade_does_change_the_value(self) -> None:
        self._sig({"ok": True, "engine": "pp-structure-v3", "engine_version": "3.7.0"})
        upgraded = self._sig({"ok": True, "engine": "pp-structure-v3",
                              "engine_version": "3.9.0"})
        self.assertEqual(upgraded, "ocr:pp-structure-v3@3.9.0")

    def test_disabled_is_off(self) -> None:
        with mock.patch.object(ocr, "_config", return_value=dict(self.cfg, url="")):
            self.assertEqual(ocr.signature(max_age=0.0), "ocr:off")


class TestEndpointBoundary(unittest.TestCase):
    """内部材料只允许发往内网 / 组网地址。"""

    def test_mesh_and_lan_addresses_are_private(self) -> None:
        for url in ("http://100.101.102.103:8766",
                    "http://192.168.1.20:8766",
                    "http://10.0.0.9:8766",
                    "http://localhost:8766",
                    "http://box.ts.net:8766"):
            allowed, _why = ocr.endpoint_is_private(url)
            self.assertTrue(allowed, url)

    def test_public_address_is_rejected(self) -> None:
        allowed, why = ocr.endpoint_is_private("http://8.8.8.8:8766")
        self.assertFalse(allowed)
        self.assertIn("公网", why)

    def test_public_endpoint_refused_without_explicit_optin(self) -> None:
        cfg = {"url": "http://8.8.8.8:8766", "token": "", "timeout": 1.0,
               "dpi": 200, "max_pages": 5, "cache": Path(tempfile.gettempdir()),
               "allow_public": False}
        with mock.patch.object(ocr, "_config", return_value=cfg):
            result = ocr.ocr_bytes("a.pdf", b"%PDF-1.4 test")
        self.assertFalse(result.ok)
        self.assertIn("数据边界", result.error)


if __name__ == "__main__":
    unittest.main()
