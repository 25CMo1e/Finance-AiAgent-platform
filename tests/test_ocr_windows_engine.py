"""Windows 侧引擎适配层的离线测试（不装 paddleocr、不碰 GPU）。

用假的 ``paddleocr`` 模块替换 ``sys.modules``，验证两条只在 Windows 上才会走到的路径：
子模块开关有没有正确传下去；以及参数名对不上时能不能退回默认配置而不是把引擎搞挂。
"""

from __future__ import annotations

import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from windows_ocr.app import engines


class _FakePipeline:
    def __init__(self, **kwargs) -> None:
        self.kwargs = kwargs

    def predict(self, input=None):  # pragma: no cover - 本测试不跑推理
        return []


def _fake_paddleocr(record: list, fail_on_kwargs: bool = False) -> types.ModuleType:
    module = types.ModuleType("paddleocr")
    module.__version__ = "3.7.0"

    def PPStructureV3(**kwargs):
        record.append(kwargs)
        if kwargs and fail_on_kwargs:
            raise TypeError("unexpected keyword argument")
        return _FakePipeline(**kwargs)

    module.PPStructureV3 = PPStructureV3
    return module


class TestDisabledModulesParsing(unittest.TestCase):
    def test_splits_and_drops_unknown_names(self) -> None:
        raw = " formula , chart ，seal, 没这个 "
        with mock.patch.dict(os.environ, {"COMPS_OCR_DISABLE": raw}):
            self.assertEqual(engines.disabled_modules(), ["chart", "formula", "seal"])

    def test_empty_when_unset(self) -> None:
        with mock.patch.dict(os.environ, {"COMPS_OCR_DISABLE": ""}):
            self.assertEqual(engines.disabled_modules(), [])


class _FakeDoc:
    """假的 PyMuPDF 文档，只够验证裁剪逻辑。"""

    def __init__(self, page_count: int) -> None:
        self.page_count = page_count
        self.closed = False

    def insert_pdf(self, doc, from_page: int = 0, to_page: int = 0) -> None:
        self.copied = (from_page, to_page)

    def save(self, path: str) -> None:
        Path(path).write_bytes(b"%PDF-1.4 clipped")

    def close(self) -> None:
        self.closed = True


def _fake_fitz(page_count: int) -> types.ModuleType:
    module = types.ModuleType("fitz")
    module.open = lambda path=None: _FakeDoc(page_count)
    return module


class TestPageLimit(unittest.TestCase):
    """页数上限必须真的执行。

    真实漏洞：Paddle 引擎收了 max_pages 却没用，PaddleOCR 的 predict 会处理整份 PDF，
    于是 100 页的文件会一路跑到底——既超出客户端的时间预算，也白占显存。
    """

    def _src(self, name: str = "doc.pdf") -> str:
        path = Path(tempfile.mkdtemp(prefix="pagelimit-")) / name
        path.write_bytes(b"%PDF-1.4 original")
        return str(path)

    def test_slices_when_over_the_cap(self) -> None:
        src = self._src()
        with mock.patch.dict(sys.modules, {"fitz": _fake_fitz(120)}):
            path, truncated = engines._limit_pdf_pages(src, 50)  # noqa: SLF001
        self.assertTrue(truncated)
        self.assertNotEqual(path, src)
        self.assertTrue(Path(path).exists(), "裁剪结果应当落盘")
        Path(path).unlink()

    def test_keeps_original_when_within_the_cap(self) -> None:
        src = self._src()
        with mock.patch.dict(sys.modules, {"fitz": _fake_fitz(10)}):
            path, truncated = engines._limit_pdf_pages(src, 50)  # noqa: SLF001
        self.assertFalse(truncated)
        self.assertEqual(path, src)

    def test_without_pymupdf_it_warns_and_keeps_the_original(self) -> None:
        """宁可慢，也不要静默截断（用户在服务端日志里能看到告警）。"""

        src = self._src()
        with mock.patch.dict(sys.modules, {"fitz": None}):
            path, truncated = engines._limit_pdf_pages(src, 50)  # noqa: SLF001
        self.assertFalse(truncated)
        self.assertEqual(path, src)

    def test_non_pdf_is_left_alone(self) -> None:
        src = self._src("photo.png")
        path, truncated = engines._limit_pdf_pages(src, 50)  # noqa: SLF001
        self.assertFalse(truncated)
        self.assertEqual(path, src)


class TestPipelineConstruction(unittest.TestCase):
    def _build(self, record: list, fail_on_kwargs: bool = False):
        module = _fake_paddleocr(record, fail_on_kwargs)
        with mock.patch.dict(sys.modules, {"paddleocr": module}):
            engine = engines.PaddleStructureEngine()
            engine._ensure()  # noqa: SLF001
            return engine

    def test_toggles_are_passed_through(self) -> None:
        record: list = []
        with mock.patch.dict(os.environ, {"COMPS_OCR_DISABLE": "formula,chart"}):
            engine = self._build(record)
        self.assertEqual(record, [{"use_formula_recognition": False,
                                   "use_chart_recognition": False}])
        self.assertEqual(engine.disabled, ["chart", "formula"])

    def test_unknown_kwargs_fall_back_to_defaults(self) -> None:
        """参数名对不上时宁可全开，也不能让引擎起不来。"""

        record: list = []
        with mock.patch.dict(os.environ, {"COMPS_OCR_DISABLE": "formula"}):
            engine = self._build(record, fail_on_kwargs=True)
        self.assertEqual(record, [{"use_formula_recognition": False}, {}])
        self.assertEqual(engine.disabled, [])
        self.assertIsInstance(engine._pipeline, _FakePipeline)  # noqa: SLF001

    def test_plain_constructor_when_nothing_disabled(self) -> None:
        record: list = []
        with mock.patch.dict(os.environ, {"COMPS_OCR_DISABLE": ""}):
            self._build(record)
        self.assertEqual(record, [{}])

    def test_constructor_failure_is_reported_as_engine_error(self) -> None:
        module = _fake_paddleocr([])

        def boom(**_kwargs):
            raise RuntimeError("CUDA out of memory")

        module.PPStructureV3 = boom
        with mock.patch.dict(sys.modules, {"paddleocr": module}), \
                mock.patch.dict(os.environ, {"COMPS_OCR_DISABLE": ""}):
            engine = engines.PaddleStructureEngine()
            ok, why = engine.available()
        self.assertFalse(ok)
        self.assertIn("CUDA out of memory", why)


if __name__ == "__main__":
    unittest.main()
