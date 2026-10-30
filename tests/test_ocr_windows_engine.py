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

try:                     # numpy 是可选依赖（项目本身零依赖），没装就跳过相关用例
    import numpy as np
except ImportError:      # pragma: no cover
    np = None  # type: ignore[assignment]


class _FakePipeline:
    def __init__(self, **kwargs) -> None:
        self.kwargs = kwargs

    def predict(self, input=None):  # pragma: no cover - 本测试不跑推理
        return []


def _fake_paddleocr(record: list, fail_on_kwargs: bool = False,
                    fail_error: Exception | None = None) -> types.ModuleType:
    module = types.ModuleType("paddleocr")
    module.__version__ = "3.7.0"

    def PPStructureV3(**kwargs):
        record.append(kwargs)
        if kwargs and fail_error is not None:
            raise fail_error
        if kwargs and fail_on_kwargs:
            raise TypeError("unexpected keyword argument")
        return _FakePipeline(**kwargs)

    module.PPStructureV3 = PPStructureV3
    return module


# 注意：这几个名字都带 _O 前缀。文件后半段还有一套给"页数裁剪"用的同名假件
# （_FakeDoc 等），Python 里后定义的会覆盖先定义的，撞名时的症状是
# "假模块行为完全不对"，很难看懂。所以两套假件刻意用不同前缀。
class _OPix:
    def __init__(self, tag: bytes = b"upright") -> None:
        self.width, self.height, self.tag = 595, 842, tag

    def tobytes(self, fmt: str) -> bytes:
        return self.tag


class _OMatrix:
    def __init__(self, a: float = 1, b: float = 1) -> None:
        self.rot = 0

    def prerotate(self, deg: int):
        self.rot = deg
        return self


class _OPage:
    def __init__(self, number: int, angle: int) -> None:
        self.number, self.angle = number, angle

    def get_pixmap(self, matrix=None, alpha=False) -> _OPix:
        """把"页面的固有角度 + 本次请求的旋转"合起来算：合起来是 0 就算正。"""

        turned = (self.angle + getattr(matrix, "rot", 0)) % 360
        return _OPix(b"upright" if turned == 0 else b"tilted")


class _ODoc:
    def __init__(self, angles: tuple[int, ...]) -> None:
        self._pages = [_OPage(i, a) for i, a in enumerate(angles)]

    def __iter__(self):
        return iter(self._pages)

    def __len__(self):
        return len(self._pages)

    def __getitem__(self, i):
        return self._pages[i]

    def close(self) -> None:
        pass

    def insert_pdf(self, src, from_page=0, to_page=0) -> None:
        self.copied = (from_page, to_page)

    def new_page(self, width=0, height=0):
        self.page_size = (width, height)      # 记下来，供断言页面尺寸对不对

        class _NP:
            def insert_image(self, rect, stream=None):
                self.stream = stream

        return _NP()

    def save(self, path: str) -> None:
        Path(path).write_bytes(b"%PDF-1.4 rebuilt")


def _fake_pymupdf(angles: tuple[int, ...], doc=None) -> types.ModuleType:
    """假 PyMuPDF（用于方向转正那一层）。见上面 _OPix 处的重名说明。"""

    module = types.ModuleType("pymupdf")
    module.open = lambda path=None: doc if doc is not None else _ODoc(angles)
    module.Matrix = _OMatrix
    module.Rect = lambda *a: None
    return module


def _fake_orientation_classifier() -> type:
    """假的方向分类模型：读 pixmap 的 tag，upright 判 0，其余判 90。"""

    class _Result:
        def __init__(self, label: int) -> None:
            self.json = {"res": {"label_names": [label], "scores": [0.9]}}

    class _Classifier:
        def predict(self, path):
            data = Path(path).read_bytes()
            return [_Result(0 if data == b"upright" else 90)]

    return _Classifier


class TestPageOrientation(unittest.TestCase):
    """送进流水线之前先把横躺的页转正。

    实测病灶：PP-StructureV3 内部的方向模块会工作（180° 倒置的正文页能逐字读对），
    但它纠正后的坐标系没有传给表格结构那一步——横躺页上的表格表头会整列错位。
    只要"原始朝向"是正的，表头就是对的。
    """

    def _apply(self, angles: tuple[int, ...], env: dict | None = None):
        module = types.ModuleType("paddleocr")
        module.DocImgOrientationClassification = _fake_orientation_classifier()
        built = _ODoc(angles)
        with mock.patch.dict(sys.modules, {"pymupdf": _fake_pymupdf(angles, built),
                                           "paddleocr": module}), \
                mock.patch.dict(os.environ, env or {"COMPS_OCR_ORIENT": "1"}, clear=False):
            path, pages = engines._Orient().apply("C:/fake.pdf", 200)  # noqa: SLF001
        return path, pages, built

    def test_upright_document_is_left_alone(self) -> None:
        """没有歪页时原样返回，不多花一点开销。"""

        path, pages, _ = self._apply((0, 0, 0))
        self.assertEqual(path, "C:/fake.pdf")
        self.assertEqual(pages, [])

    def test_rotated_page_triggers_a_rebuild(self) -> None:
        path, pages, _ = self._apply((0, 90, 0))
        self.assertEqual(pages, [2], "应报出第 2 页（1 起算）")
        self.assertNotEqual(path, "C:/fake.pdf")
        self.assertTrue(Path(path).exists())
        Path(path).unlink()

    def test_rebuilt_page_keeps_true_physical_size(self) -> None:
        """重建页按**真实物理尺寸**建，配合降低的渲染 DPI 让流水线放大约 1.3 倍。

        实测（同一张会判错的横躺表格，四个对照）：流水线放大约 1.2~1.44 倍时判对，
        1:1 或缩小则判错。所以渲染 DPI 用 _Orient.UPRIGHT_DPI 而不是调用方的 dpi，
        页面尺寸仍取其真实物理尺寸（像素 ÷ 渲染倍率）。
        """

        _, _, doc = self._apply((0, 90))
        width, height = doc.page_size
        zoom = engines._Orient.UPRIGHT_DPI / 72.0      # 假 pixmap 固定 595x842
        self.assertAlmostEqual(width, 595 / zoom, places=3)
        self.assertAlmostEqual(height, 842 / zoom, places=3)
        # 流水线按固定 144 DPI 渲染：放大倍数 = 144 / UPRIGHT_DPI，用这个 DPI 时应约 1.31x
        raster = (595 / zoom) / 72 * 144
        self.assertAlmostEqual(raster / 595, 144 / engines._Orient.UPRIGHT_DPI, places=3)
        self.assertGreaterEqual(raster / 595, 1.2)
        self.assertLessEqual(raster / 595, 1.44)

    def test_can_be_switched_off(self) -> None:
        path, pages, _ = self._apply((0, 90), {"COMPS_OCR_ORIENT": "0"})
        self.assertEqual(path, "C:/fake.pdf")
        self.assertEqual(pages, [])

    def test_missing_model_is_harmless(self) -> None:
        """方向模型不可用时只是"这一层不生效"，不能影响 OCR 本身。"""

        with mock.patch.dict(sys.modules, {"pymupdf": _fake_pymupdf((0, 90)),
                                           "paddleocr": None}), \
                mock.patch.dict(os.environ, {"COMPS_OCR_ORIENT": "1"}, clear=False):
            path, pages = engines._Orient().apply("C:/fake.pdf", 200)  # noqa: SLF001
        self.assertEqual(path, "C:/fake.pdf")
        self.assertEqual(pages, [])


@unittest.skipIf(np is None, "需要 numpy（补丁处理的是检测框数组）")
class TestPaddlexMultiTableFix(unittest.TestCase):
    """上游多表格单元格错配的运行时补丁（PaddleX PR #4756，未被合并）。

    现象：多张表格的裁剪被放进同一批次，NMS 打乱顺序后，原实现按「扁平顺序 +
    box_nums 切片」分组，于是单元格被分给错误的表格/列。单表不触发。
    """

    def test_reordered_batch_is_regrouped_by_batch_index(self) -> None:
        from windows_ocr.app import paddlex_fix

        # 两张表，分别 3 / 2 个框；但返回顺序被打乱成「表2 的 2 个框在前」
        boxes = np.arange(5 * 4, dtype=np.float32).reshape(5, 4)
        box_nums = np.array([3, 2])
        batch_inds = np.array([1, 1, 0, 0, 0])
        got = paddlex_fix._group_by_batch_index([boxes, box_nums, batch_inds])  # noqa: SLF001
        self.assertEqual([len(g["boxes"]) for g in got], [3, 2])
        np.testing.assert_array_equal(got[0]["boxes"], boxes[[2, 3, 4]])   # 表1 的框
        np.testing.assert_array_equal(got[1]["boxes"], boxes[[0, 1]])      # 表2 的框

    def test_in_order_batch_still_regroups_identically(self) -> None:
        from windows_ocr.app import paddlex_fix

        boxes = np.arange(5 * 4, dtype=np.float32).reshape(5, 4)
        got = paddlex_fix._group_by_batch_index(                           # noqa: SLF001
            [boxes, np.array([3, 2]), np.array([0, 0, 0, 1, 1])])
        np.testing.assert_array_equal(got[0]["boxes"], boxes[:3])
        np.testing.assert_array_equal(got[1]["boxes"], boxes[3:])

    def test_without_batch_inds_falls_back(self) -> None:
        """拿不到 batch_inds 就返回 None，交回原实现——那种情况下原实现本来就对。"""

        from windows_ocr.app import paddlex_fix

        boxes = np.zeros((5, 4), dtype=np.float32)
        self.assertIsNone(                                               # noqa: SLF001
            paddlex_fix._group_by_batch_index([boxes, np.array([3, 2])]))
        # 三维浮点数组是分割 mask，不能被误当成 batch_inds
        masks = np.zeros((5, 10, 10), dtype=np.float32)
        self.assertIsNone(                                               # noqa: SLF001
            paddlex_fix._group_by_batch_index([boxes, np.array([3, 2]), masks]))

    def test_switch_and_missing_paddlex_are_harmless(self) -> None:
        from windows_ocr.app import paddlex_fix

        with mock.patch.dict(os.environ, {"COMPS_OCR_PADDLEX_FIX": "0"}, clear=False):
            self.assertFalse(paddlex_fix.enabled())
            self.assertIn("未打补丁", paddlex_fix.apply())
        # 本机没装 paddlex：apply 只能返回说明，绝不能抛异常
        with mock.patch.dict(os.environ, {"COMPS_OCR_PADDLEX_FIX": "1"}, clear=False):
            self.assertTrue(paddlex_fix.enabled())
            self.assertIsInstance(paddlex_fix.apply(), str)

    def test_apply_is_idempotent_and_reversible(self) -> None:
        import sys
        import types as _types

        from windows_ocr.app import paddlex_fix

        class _Pred:
            def _format_output(self, pred):
                return "original"

        pkg = _types.ModuleType("paddlex")
        pkg.inference = _types.ModuleType("paddlex.inference")
        pkg.inference.models = _types.ModuleType("paddlex.inference.models")
        pkg.inference.models.object_detection = _types.ModuleType(
            "paddlex.inference.models.object_detection")
        pkg.inference.models.object_detection.predictor = _types.ModuleType(
            "paddlex.inference.models.object_detection.predictor")
        pkg.inference.models.object_detection.predictor.DetRunnerPredictor = _Pred
        with mock.patch.dict(sys.modules, {
                "paddlex": pkg,
                "paddlex.inference": pkg.inference,
                "paddlex.inference.models": pkg.inference.models,
                "paddlex.inference.models.object_detection":
                    pkg.inference.models.object_detection,
                "paddlex.inference.models.object_detection.predictor":
                    pkg.inference.models.object_detection.predictor}), \
                mock.patch.dict(os.environ, {"COMPS_OCR_PADDLEX_FIX": "1"}, clear=False):
            before = _Pred._format_output
            self.assertIn("已打补丁", paddlex_fix.apply())
            self.assertIsNot(_Pred._format_output, before, "方法应被替换")
            self.assertTrue(getattr(_Pred._format_output, "_comps_patched", False))
            self.assertIn("已打过补丁", paddlex_fix.apply())        # 幂等
            self.assertIn("已撤回", paddlex_fix.unapply())
            self.assertIs(_Pred._format_output, before, "方法应被还原")
            self.assertEqual(_Pred()._format_output(None), "original")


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


class _RenderPix:
    def __init__(self, tag: bytes) -> None:
        self.tag = tag

    def tobytes(self, _fmt: str) -> bytes:
        return self.tag


class _RenderPage:
    def __init__(self, number: int) -> None:
        self.number = number

    def get_pixmap(self, matrix=None, alpha=False) -> _RenderPix:
        return _RenderPix(f"page-{self.number}".encode())


class _RenderDoc:
    def __init__(self, page_count: int) -> None:
        self.pages = [_RenderPage(i) for i in range(page_count)]

    def __iter__(self):
        return iter(self.pages)

    def close(self) -> None:
        pass


def _fake_render_fitz(page_count: int) -> types.ModuleType:
    module = types.ModuleType("fitz")
    module.open = lambda path=None: _RenderDoc(page_count)
    module.Matrix = lambda *_args: object()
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

    def test_zero_renders_every_page(self) -> None:
        """CPU 兜底引擎也必须把 0 理解成不设页数上限，包括 500 页以上。"""

        with mock.patch.dict(sys.modules, {"fitz": _fake_render_fitz(501)}):
            pages = engines._render_pdf_pages("doc.pdf", 200, 0)  # noqa: SLF001
        self.assertEqual(len(pages), 501)
        self.assertEqual(pages[-1], b"page-500")

    def test_zero_does_not_clip_a_pdf(self) -> None:
        src = self._src()
        with mock.patch.dict(sys.modules, {"fitz": _fake_fitz(501)}):
            path, truncated = engines._limit_pdf_pages(src, 0)  # noqa: SLF001
        self.assertFalse(truncated)
        self.assertEqual(path, src)

    def test_positive_cap_still_limits_cpu_rendering(self) -> None:
        with mock.patch.dict(sys.modules, {"fitz": _fake_render_fitz(73)}):
            pages = engines._render_pdf_pages("doc.pdf", 200, 12)  # noqa: SLF001
        self.assertEqual(len(pages), 12)


class _Page:
    """假的结果条目，带 Paddle 风格的 page_index。"""

    def __init__(self, markdown: str, page: int | None = None) -> None:
        self.markdown = markdown
        self.json = {"page_index": page} if page is not None else {}


class TestPageOrdering(unittest.TestCase):
    """页序不能靠运气。

    真实事故：源 PDF 页序正常（第 6 页是 1.1 定义、第 15 页是 12.2），但整份输出里
    1.1 跑到了 76% 的位置。这里锁住两条：页号取真实值、每页打标记。
    """

    def test_natural_sort_beats_lexicographic(self) -> None:
        names = ["x_page_1.md", "x_page_10.md", "x_page_2.md"]
        got = [p.name for p in sorted(map(Path, names), key=engines._natural_key)]  # noqa: SLF001
        self.assertEqual(got, ["x_page_1.md", "x_page_2.md", "x_page_10.md"],
                         "字典序会把 page_10 排到 page_2 前面")

    def test_page_index_prefers_the_real_page_number(self) -> None:
        self.assertEqual(engines._item_page_index(_Page("x", 4), 1), 5)  # noqa: SLF001
        self.assertEqual(engines._item_page_index(_Page("x"), 7), 7)     # noqa: SLF001

    def test_every_page_gets_a_marker(self) -> None:
        out = engines._collect_paddle_markdown(  # noqa: SLF001
            [_Page("甲", 0), _Page("乙", 1)], tempfile.mkdtemp())
        self.assertIn("<!-- page 1 -->", out)
        self.assertIn("<!-- page 2 -->", out)
        self.assertLess(out.index("page 1"), out.index("page 2"))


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
        self.assertEqual(record, [{"use_doc_orientation_classify": True,
                                   "use_formula_recognition": False,
                                   "use_chart_recognition": False}])
        self.assertEqual(engine.disabled, ["chart", "formula"])

    def test_unknown_kwargs_fall_back_to_defaults(self) -> None:
        """参数名对不上时宁可全开，也不能让引擎起不来。"""

        record: list = []
        with mock.patch.dict(os.environ, {"COMPS_OCR_DISABLE": "formula"}):
            engine = self._build(record, fail_on_kwargs=True)
        self.assertEqual(record, [{"use_doc_orientation_classify": True,
                                   "use_formula_recognition": False}, {}])
        self.assertEqual(engine.disabled, [])
        self.assertIsInstance(engine._pipeline, _FakePipeline)  # noqa: SLF001

    def test_valueerror_is_tolerated_too(self) -> None:
        """paddlex 对陌生参数抛的是 ValueError（不是 Python 原生的 TypeError）。

        真实事故：只兜了 TypeError，于是 ``Unknown argument`` 直接把引擎带下去，
        远程 OCR 整个不可用。
        """

        record: list = []
        module = _fake_paddleocr(record, fail_error=ValueError(
            "Unknown argument: use_doc_orientation_classify"))
        with mock.patch.dict(sys.modules, {"paddleocr": module}), \
                mock.patch.dict(os.environ, {"COMPS_OCR_DISABLE": ""}):
            engine = engines.PaddleStructureEngine()
            ok, why = engine.available()
        self.assertTrue(ok, why)
        self.assertEqual(record, [{"use_doc_orientation_classify": True}, {}])
        self.assertIsInstance(engine._pipeline, _FakePipeline)  # noqa: SLF001

    def test_page_orientation_is_on_by_default(self) -> None:
        """整页方向分类默认打开。

        它是把横躺的扫描页转正的那一环；关着的时候表格列序会按横躺的坐标算，
        表头整列错位（实测：43 页协议里有一页整页旋转 90°）。
        """

        record: list = []
        with mock.patch.dict(os.environ, {"COMPS_OCR_DISABLE": ""}):
            self._build(record)
        self.assertEqual(record, [{"use_doc_orientation_classify": True}])

    def test_page_orientation_can_be_disabled_for_an_ab_test(self) -> None:
        record: list = []
        with mock.patch.dict(os.environ, {"COMPS_OCR_DISABLE": "orientation"}):
            self._build(record)
        self.assertFalse(record[-1]["use_doc_orientation_classify"])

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


@unittest.skipIf(np is None, "需要 numpy（残条修复在像素上做检测）")
class TestFragmentStrip(unittest.TestCase):
    """转正页顶部「跨页残条」的检测与擦除（engines._fragment_top_strip）。

    实测病灶：跨页表格在本页顶端只剩薄薄一条续行（"动）。"这类行尾）时，结构模型会
    把下面几行的行界切到行内部，两家公司的内容互相串行。擦掉残条带上方的表格边框线
    即可恢复（110/120/144 三档 + 整份 43 页文档端到端均验证过）。
    """

    @staticmethod
    def _pix(width, height, lines, text_pixels=None):
        """构造一个假 pixmap：白底 + 指定横线 + 稀疏文字像素。"""

        gray = np.full((height, width), 255, dtype=np.uint8)
        for y0, y1, x0, x1 in lines:
            gray[y0:y1 + 1, x0:x1 + 1] = 40
        for y, xs in (text_pixels or []):
            for x in xs:
                gray[y, x] = 40
        rgb = np.repeat(gray[:, :, None], 3, axis=2)
        return types.SimpleNamespace(width=width, height=height, n=3,
                                     stride=width * 3, samples=rgb.tobytes())

    def test_fragment_band_detected(self) -> None:
        """两线相距 13px（≤20pt）、带内只有零星文字 → 命中，返回擦除矩形。"""

        pix = self._pix(400, 100, [(20, 20, 10, 390), (33, 33, 10, 390)],
                        text_pixels=[(26, [200, 204, 208, 212])])
        strip = engines._fragment_top_strip(pix, 1.0)          # noqa: SLF001
        self.assertIsNotNone(strip)
        x0, y0, x1, y1 = strip
        self.assertLessEqual(x0, 10)
        self.assertGreaterEqual(x1, 390)
        self.assertAlmostEqual(y0, 18.8, places=1)
        self.assertAlmostEqual(y1, 21.2, places=1)

    def test_normal_header_row_rejected(self) -> None:
        """两线相距 27px（>20pt）：正常首行（如第 33 页表头），不动。"""

        pix = self._pix(400, 100, [(20, 20, 10, 390), (47, 47, 10, 390)])
        self.assertIsNone(engines._fragment_top_strip(pix, 1.0))  # noqa: SLF001

    def test_dense_band_rejected(self) -> None:
        """间距够近但带内布满文字（一段数据行）：不动。"""

        text = [(y, list(range(20, 380, 7))) for y in range(23, 31)]
        pix = self._pix(400, 100, [(20, 20, 10, 390), (33, 33, 10, 390)],
                        text_pixels=text)
        self.assertIsNone(engines._fragment_top_strip(pix, 1.0))  # noqa: SLF001

    def test_missing_lines_rejected(self) -> None:
        one = self._pix(400, 100, [(20, 20, 10, 390)])
        blank = self._pix(400, 100, [])
        self.assertIsNone(engines._fragment_top_strip(one, 1.0))   # noqa: SLF001
        self.assertIsNone(engines._fragment_top_strip(blank, 1.0))  # noqa: SLF001

    def test_switch_off(self) -> None:
        pix = self._pix(400, 100, [(20, 20, 10, 390), (33, 33, 10, 390)])
        with mock.patch.dict(os.environ, {"COMPS_OCR_FRAGMENT_FIX": "0"},
                             clear=False):
            self.assertIsNone(engines._fragment_top_strip(pix, 1.0))  # noqa: SLF001

    def test_gap_limit_env(self) -> None:
        pix = self._pix(400, 100, [(20, 20, 10, 390), (33, 33, 10, 390)])
        with mock.patch.dict(os.environ, {"COMPS_OCR_FRAGMENT_GAP_PT": "10"},
                             clear=False):
            self.assertIsNone(engines._fragment_top_strip(pix, 1.0))  # noqa: SLF001

    def test_foreign_objects_never_raise(self) -> None:
        """既有假件（只有 tobytes/tag 的 _OPix）和任意对象都必须安全返回 None。"""

        self.assertIsNone(engines._fragment_top_strip(_OPix(), 1.0))  # noqa: SLF001
        self.assertIsNone(engines._fragment_top_strip(object(), 1.0))  # noqa: SLF001

    def test_line_scanner_tolerates_small_gaps(self) -> None:
        """扫描件的线条常有小缺口：2px 断口算同一条线。"""

        dark = np.zeros((40, 400), dtype=bool)
        dark[20, 10:200] = True
        dark[20, 202:390] = True            # 2px 断口
        lines = engines._long_horizontal_lines(dark)              # noqa: SLF001
        self.assertEqual(len(lines), 1)
        self.assertGreaterEqual(lines[0][3], 389)

    def test_strip_erase_failure_does_not_break_the_rebuild(self) -> None:
        """擦除本身出错也只是"这一层不生效"：重建照常完成，绝不能把 OCR 拖下水。"""

        class _ExplodingPage:
            def insert_image(self, rect, stream=None):
                pass

            def draw_rect(self, *args, **kwargs):
                raise RuntimeError("boom")

        class _Doc(_ODoc):
            def new_page(self, width=0, height=0):
                self.page_size = (width, height)
                return _ExplodingPage()

        module = types.ModuleType("paddleocr")
        module.DocImgOrientationClassification = _fake_orientation_classifier()
        built = _Doc((0, 90))
        with mock.patch.dict(sys.modules, {"pymupdf": _fake_pymupdf((0, 90), built),
                                           "paddleocr": module}), \
                mock.patch.dict(os.environ, {"COMPS_OCR_ORIENT": "1"}, clear=False), \
                mock.patch.object(engines, "_fragment_top_strip",
                                  return_value=(1.0, 2.0, 3.0, 4.0)):
            path, pages = engines._Orient().apply("C:/fake.pdf", 200)  # noqa: SLF001
        self.assertEqual(pages, [2])
        self.assertNotEqual(path, "C:/fake.pdf")
        self.assertTrue(Path(path).exists())
        Path(path).unlink()


if __name__ == "__main__":
    unittest.main()
