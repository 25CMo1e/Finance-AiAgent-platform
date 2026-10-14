"""Windows 侧引擎适配层的离线测试（不装 paddleocr、不碰 GPU）。

用假的 ``paddleocr`` 模块替换 ``sys.modules``，验证两条只在 Windows 上才会走到的路径：
子模块开关有没有正确传下去；以及参数名对不上时能不能退回默认配置而不是把引擎搞挂。
"""

from __future__ import annotations

import os
import sys
import types
import unittest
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
