"""OCR 引擎适配层：把「文件字节 → 文本 / Markdown」抽象成可插拔实现。

服务只依赖 ``Engine`` 这一个接口，换引擎不动 API、也不动 Mac 侧代码。目前两个实现：

* ``PaddleStructureEngine`` —— PaddleOCR 3.x 的 PP-StructureV3，GPU 跑，中文 + 表格 +
  版面还原最强，输出 Markdown，是这个项目的首选；
* ``RapidOCREngine`` —— ``rapidocr-onnxruntime``，CPU 兜底，CUDA 装不动时保证服务可用。

选择顺序由环境变量 ``COMPS_OCR_ENGINE`` 决定（``paddle`` / ``rapid`` / ``auto``）。
``auto`` 会优先用 Paddle（能初始化成功就用），否则退回 Rapid。
"""

from __future__ import annotations

import io
import os
import re
import shutil
import tempfile
import time
import zipfile
from pathlib import Path

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff", ".webp"}
PDF_EXTS = {".pdf"}


def _default_cache_dirs() -> None:
    """把模型权重默认落到项目目录，而不是 C 盘的用户目录。

    PaddleX 默认写在 ``~/.paddlex``（Windows 即 ``C:\\Users\\<你>\\.paddlex``），
    HuggingFace 系走 ``~/.cache/huggingface``。用 ``setdefault`` 让你显式设过的环境变量
    优先；必须在 import paddlex / paddleocr **之前**执行才生效，所以放在模块顶层。
    """

    project = Path(__file__).resolve().parents[2]      # 仓库根目录
    os.environ.setdefault("PADDLE_PDX_CACHE_HOME", str(project / ".paddlex"))
    os.environ.setdefault("HF_HOME", str(project / ".hf_cache"))


_default_cache_dirs()


# --------------------------------------------------------------------------- #
# 子模块开关
# --------------------------------------------------------------------------- #

# PP-StructureV3 默认把版面、表格、公式、图表、印章全跑一遍。财务 / 尽调材料里公式和
# 曲线图基本用不上，而它们既占显存又拖慢推理（6GB 卡上尤其明显）。
# 用 ``COMPS_OCR_DISABLE=formula,chart,seal`` 按需关掉。
_MODULE_KWARGS = {
    "orientation": "use_doc_orientation_classify",
    "unwarping": "use_doc_unwarping",
    "textline": "use_textline_orientation",
    "table": "use_table_recognition",
    "formula": "use_formula_recognition",
    "chart": "use_chart_recognition",
    "seal": "use_seal_recognition",
}


def disabled_modules() -> list[str]:
    """读 ``COMPS_OCR_DISABLE``，只保留认识的模块名（容忍中文逗号与多余空格）。"""

    raw = (os.environ.get("COMPS_OCR_DISABLE") or "").replace("，", ",")
    wanted = {part.strip().lower() for part in raw.split(",") if part.strip()}
    return sorted(name for name in wanted if name in _MODULE_KWARGS)


# 默认必须打开的开关。Paddle 这几个的默认值是 False，但对本项目是错的：
# 整页方向分类（use_doc_orientation_classify）负责把横躺的扫描页转正。关着的时候，
# 表格列序会按横躺的坐标去算——实测一份 43 页协议里有一页整页旋转 90°，表头 9 列
# 全部错位；把那张图手动转正后，表头与原文列序一字不差。
# 想关掉做对照：COMPS_OCR_DISABLE=orientation
_DEFAULT_ENABLE = {"use_doc_orientation_classify": True}


class EngineError(RuntimeError):
    """引擎不可用或推理失败；消息会原样回给调用方，所以要写人话。"""


class Engine:
    """引擎接口。``run`` 收到原始字节，返回 (文本, 元信息)。"""

    name = "base"
    version = "?"

    def available(self) -> tuple[bool, str]:
        """能否用：(True, "") 或 (False, 原因)。用于 /health 与自动降级判断。"""

        raise NotImplementedError

    def run(self, filename: str, data: bytes, dpi: int, max_pages: int) -> tuple[str, dict]:
        raise NotImplementedError


# --------------------------------------------------------------------------- #
# 共用小工具
# --------------------------------------------------------------------------- #


def _write_temp(filename: str, data: bytes) -> str:
    """把上传的字节落到临时文件——两个引擎都要真实路径而不是内存流。"""

    suffix = Path(filename).suffix.lower()
    fd, path = tempfile.mkstemp(suffix=suffix or ".bin")
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    return path


def _render_pdf_pages(path: str, dpi: int, max_pages: int) -> list[bytes]:
    """把 PDF 逐页渲染成 PNG 字节；需要 PyMuPDF。"""

    try:
        import fitz  # PyMuPDF
    except ImportError as exc:  # pragma: no cover - 取决于运行环境
        raise EngineError("需要 PyMuPDF 才能渲染 PDF（pip install pymupdf）") from exc

    out: list[bytes] = []
    doc = fitz.open(path)
    try:
        zoom = dpi / 72.0
        matrix = fitz.Matrix(zoom, zoom)
        for page in doc:
            if max_pages > 0 and len(out) >= max_pages:
                break
            pix = page.get_pixmap(matrix=matrix, alpha=False)
            out.append(pix.tobytes("png"))
    finally:
        doc.close()
    return out


def _limit_pdf_pages(path: str, max_pages: int) -> tuple[str, bool]:
    """按页数上限裁剪 PDF → ``(要处理的路径, 是否发生了截断)``。

    PaddleOCR 的 ``predict`` 会处理**整份** PDF，不受 ``max_pages`` 约束——不裁的话
    100 页的文件会一路跑到底：既超出客户端的时间预算，也白占显存。裁剪需要 PyMuPDF；
    没有它时按原文件处理并打印告警（宁可慢，也别静默截断）。
    """

    if max_pages <= 0 or not path.lower().endswith(".pdf"):
        return path, False
    try:
        import fitz  # PyMuPDF
    except ImportError:
        print("[engine] 没有 PyMuPDF，无法按页数上限裁剪")
        return path, False
    try:
        doc = fitz.open(path)
    except Exception as exc:  # noqa: BLE001
        print(f"[engine] 打开 PDF 失败，按原文件处理：{type(exc).__name__}: {exc}")
        return path, False
    try:
        if doc.page_count <= max_pages:
            return path, False
        out = fitz.open()
        try:
            out.insert_pdf(doc, from_page=0, to_page=max_pages - 1)
            fd, clipped = tempfile.mkstemp(suffix=".pdf")
            os.close(fd)
            out.save(clipped)
            print(f"[engine] 共 {doc.page_count} 页，按上限只解析前 {max_pages} 页")
            return clipped, True
        finally:
            out.close()
    except Exception as exc:  # noqa: BLE001
        print(f"[engine] 裁剪页数失败，按原文件处理：{type(exc).__name__}: {exc}")
        return path, False
    finally:
        doc.close()


# --------------------------------------------------------------------------- #
# 流水线之前：把横躺的页面转正
# --------------------------------------------------------------------------- #

# 为什么必须在流水线**之前**做：实测 PP-StructureV3 内部的方向模块会工作
# （180° 倒置的正文页，41 行里只有 3 个标点不同，其余逐字读对），但它纠正后的
# 坐标系没有传给表格结构那一步——横躺页上的表格表头会整列错位（「序号」跑到第 7 列）。
# 只要"原始朝向"是正的，表头就是对的。
# COMPS_OCR_ORIENT=0 可关闭这一层。


# 「跨页残条」修复：跨页表格在本页顶端只剩一条薄薄的续行（上一页切走的行尾），
# 且带内几乎无字。实测这种几何会让结构模型把下面几行的行界切到行内部——同一张
# 表（三凯协议第 33/34 页），110/120 档下第 34 页两家公司的内容互相串行、公司名
# 被拼在一起；100/132/144 档下也各有一两行错开。把残条带上方那条表格边框线擦掉，
# 整页行界立即恢复正确（110/120/144 三档 + 整份 43 页文档端到端均验证）。
# 判据刻意收紧到「两条长横线相距 ≤20 磅 且 带内暗像素占比 ≤5%」：
# 正常表头行（本页 33 页的实测值：26.8 磅、9.2% 有字）不会误判；即便误擦，
# 对照实验（擦掉第 33 页上边框）显示表格结构不受影响。
# COMPS_OCR_FRAGMENT_FIX=0 可关闭；阈值可用 COMPS_OCR_FRAGMENT_GAP_PT 调整。
_FRAGMENT_GAP_PT = 20.0        # 残条带最大高度（磅）
_FRAGMENT_MAX_DARK = 0.05      # 残条带内暗像素占比上限
_FRAGMENT_WARNED = {"numpy": False}


def _fragment_fix_enabled() -> bool:
    raw = (os.environ.get("COMPS_OCR_FRAGMENT_FIX") or "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


def _fragment_gap_limit() -> float:
    try:
        return float(os.environ.get("COMPS_OCR_FRAGMENT_GAP_PT") or _FRAGMENT_GAP_PT)
    except ValueError:
        return _FRAGMENT_GAP_PT


def _long_horizontal_lines(dark, min_frac: float = 0.30,
                           gap: int = 2, row_gap: int = 2):
    """在二维布尔数组里找「长横线」，返回 [(y0, y1, x0, x1), ...]（像素坐标）。

    行内允许 ≤``gap`` 像素的断口（扫描件线条常有小缺口）；相邻行（间隔
    ≤``row_gap``）并作同一条线。只为残条判据服务，故意写得保守。
    """

    height, width = dark.shape
    min_len = max(8, int(round(width * min_frac)))
    lines = []
    for y in range(height):
        if int(dark[y].sum()) < min_len * 0.4:      # 先粗筛，省掉逐像素扫描
            continue
        row = dark[y]
        best_len = best_start = 0
        start, gap_run = -1, 0
        for x in range(width):
            if row[x]:
                if start < 0:
                    start = x
                gap_run = 0
                if x - start + 1 > best_len:
                    best_len, best_start = x - start + 1, start
            else:
                gap_run += 1
                if gap_run > gap:
                    start = -1
        if best_len < min_len:
            continue
        x0, x1 = best_start, best_start + best_len - 1
        if lines and y - lines[-1][1] <= row_gap:
            ly0, ly1, lx0, lx1 = lines[-1]
            lines[-1] = (ly0, y, min(lx0, x0), max(lx1, x1))
        else:
            lines.append((y, y, x0, x1))
    return lines


def _fragment_top_strip(pix, zoom: float):
    """转正页顶部若有「跨页残条」，返回要擦掉的矩形 (x0, y0, x1, y1)（磅）；否则 None。

    任何前提不满足/任何异常都返回 None——不修可以，改错不行。
    """

    if not _fragment_fix_enabled():
        return None
    try:
        import numpy as np
    except Exception:  # noqa: BLE001
        if not _FRAGMENT_WARNED["numpy"]:
            _FRAGMENT_WARNED["numpy"] = True
            print("[orient] 没有 numpy，跳过残条修复")
        return None
    try:
        width, height, channels = pix.width, pix.height, pix.n
        stride = pix.stride
        arr = np.frombuffer(pix.samples, dtype=np.uint8)
        arr = arr[:height * stride].reshape(height, stride)
        arr = arr[:, :width * channels].reshape(height, width, channels)
        gray = arr[..., :3].mean(axis=2)
        dark = gray < 150
        lines = _long_horizontal_lines(dark)
        if len(lines) < 2:
            return None
        (y0a, y1a, x0a, x1a), (y0b, _, _, _) = lines[0], lines[1]
        if (y0b - y1a) / zoom > _fragment_gap_limit():
            return None
        band = dark[y1a + 1:y0b]
        if band.size and float(band.mean()) > _FRAGMENT_MAX_DARK:
            return None
        pad = 1.2
        return (max(0.0, x0a / zoom - 3.0), y0a / zoom - pad,
                min(width / zoom, x1a / zoom + 3.0), y1a / zoom + pad)
    except Exception:  # noqa: BLE001
        return None


class _Orient:
    """用 DocImgOrientationClassification 逐页判角度，把歪的页重建成正的。"""

    PROBE_DPI = 100          # 判角度用的低分辨率，够用且快

    # 重建页用的渲染 DPI。**刻意低于配置 DPI**——同一张会判错的图（横躺的分支机构表，
    # 源件是 264 DPI 的 JPEG 扫描件）做四个对照，只有"流水线把页面放大约 1.2~1.44 倍"
    # 这一档判对：
    #     1.20x ✅   1.44x ✅   1:1（直接喂图 / 精确同尺寸）❌   0.54x ❌   4.0x ❌
    # 放大相当于一次低通，把源扫描件的 JPEG 振铃抹掉；1:1 或缩小会把振铃原样带进去。
    # 按 110 DPI 渲染、页面用真实物理尺寸，流水线按它固定的 144 DPI 渲染即得约 1.31x。
    # 只影响"需要转正的页"，正常页不走这条路径。
    UPRIGHT_DPI = 110

    def __init__(self) -> None:
        self._model = None
        self._fitz = None
        self._tmp = None
        self._tried = False

    def enabled(self) -> bool:
        raw = (os.environ.get("COMPS_OCR_ORIENT") or "1").strip().lower()
        return raw not in ("0", "false", "no", "off")

    def _ensure(self) -> bool:
        """懒加载 PyMuPDF 与方向模型；任何一步失败都只是"这一层不生效"。"""

        if self._tried:
            return self._model is not None
        self._tried = True
        try:
            import pymupdf
            self._fitz = pymupdf
        except ImportError:
            try:
                import fitz as pymupdf
                self._fitz = pymupdf
            except ImportError:
                print("[orient] 没有 PyMuPDF，跳过转正")
                return False
        try:
            from paddleocr import DocImgOrientationClassification

            self._model = DocImgOrientationClassification()
        except Exception as exc:  # noqa: BLE001
            print(f"[orient] 方向模型不可用（{type(exc).__name__}: {exc}），跳过转正")
            return False
        fd, path = tempfile.mkstemp(suffix=".png")
        os.close(fd)
        self._tmp = path
        return True

    def _angle(self, png: bytes) -> int:
        """这一页当前旋转了多少度（0/90/180/270）；判不出来返回 -1。

        注意必须传**文件路径**：predict 的参数是可迭代的，直接给 bytes 会被当成
        "一批输入"逐字节跑（实测踩过，输出直接爆掉）。
        """

        try:
            with open(self._tmp, "wb") as fh:
                fh.write(png)
            results = self._model.predict(self._tmp)
        except Exception:  # noqa: BLE001
            return -1
        if not isinstance(results, (list, tuple)):
            results = list(results)
        if not results:
            return -1
        data = getattr(results[0], "json", None) or {}
        names = (data.get("res") or {}).get("label_names") or []
        try:
            return int(str(names[0]))
        except (IndexError, ValueError):
            return -1

    def _upright(self, page, angle: int, zoom: float):
        """按角度转正，并自检：转完再判一次，确认模型说的是 0。"""

        fitz = self._fitz
        for correction in ((360 - angle) % 360, angle):
            if not correction:
                continue
            pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom).prerotate(correction),
                                  alpha=False)
            if self._angle(pix.tobytes("png")) == 0:
                return pix
        print(f"[orient] 第 {page.number + 1} 页两个方向都试过仍判不出 0，保留原样")
        return page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False)

    def apply(self, path: str, dpi: int) -> tuple[str, list[int]]:
        """把歪的页转正 → ``(要处理的文件路径, 被转正的页码)``。

        没有歪页时**原样返回**，一点开销都不多花。有歪页时重建一份 PDF：正的页原样
        拷进去（保留原始画质），歪的页用转正后的位图替换。
        """

        if not self.enabled() or not self._ensure():
            return path, []
        fitz = self._fitz
        started = time.time()
        src = fitz.open(path)
        try:
            probe = fitz.Matrix(self.PROBE_DPI / 72.0, self.PROBE_DPI / 72.0)
            bad: dict[int, int] = {}
            angles: list[int] = []
            for index, page in enumerate(src):
                angle = self._angle(page.get_pixmap(matrix=probe, alpha=False).tobytes("png"))
                angles.append(angle)
                if angle > 0:
                    bad[index] = angle
            spent = time.time() - started
            # 逐页把判定结果打出来——判断得准不准，看这一行就知道。
            # 位置就是页码（从第 1 页起），? 表示这一页没判出来。
            shown = " ".join("?" if a < 0 else str(a) for a in angles)
            print(f"[orient] 逐页角度（按页序，第1页起）: {shown}")
            if not bad:
                print(f"[orient] 逐页判完 {len(src)} 页，都是正的（耗时 {spent:.1f}s）")
                return path, []
            pages = [i + 1 for i in bad]
            print(f"[orient] 逐页判完 {len(src)} 页（耗时 {spent:.1f}s）："
                  f"第 {pages} 页旋转 {list(bad.values())}°，转正后重建")
            out = fitz.open()
            try:
                # 用 UPRIGHT_DPI 而不是调用方给的 dpi：见它上面的对照说明。
                dpi = int(os.environ.get("COMPS_OCR_UPRIGHT_DPI") or self.UPRIGHT_DPI)
                zoom = dpi / 72.0
                for index, page in enumerate(src):
                    if index not in bad:
                        out.insert_pdf(src, from_page=index, to_page=index)
                        continue
                    pix = self._upright(page, bad[index], zoom)
                    # 页面尺寸的单位是**点**（1/72 英寸），不是像素：像素数要除以
                    # 渲染倍率才是真实物理尺寸。直接拿像素当点会让页面放大 zoom 倍
                    # （实测 A4 变成 A2），流水线再渲染就超出它的 4000px 上限、
                    # 被强制降采样，那一页的精度和尺度都跟别的页对不上。
                    w_pt, h_pt = pix.width / zoom, pix.height / zoom
                    rect = fitz.Rect(0, 0, w_pt, h_pt)
                    new_page = out.new_page(width=w_pt, height=h_pt)
                    new_page.insert_image(rect, stream=pix.tobytes("png"))
                    # 顶部跨页残条：擦掉残条带上方的表格边框线（见上面的对照说明）
                    strip = _fragment_top_strip(pix, zoom)
                    if strip is not None:
                        # 兜底再兜底：这一层只是可选的修复，连"擦除本身出错"也不允许
                        # 把整次 OCR 拖下水——失败就原样保留（等同没开这个功能）。
                        try:
                            new_page.draw_rect(fitz.Rect(*strip), color=None,
                                               fill=(1, 1, 1))
                        except Exception as exc:  # noqa: BLE001
                            print(f"[orient] 第 {index + 1} 页擦除残条边框失败，"
                                  f"按原样保留（{type(exc).__name__}: {exc}）")
                        else:
                            print(f"[orient] 第 {index + 1} 页顶部有跨页残条，"
                                  f"已擦除其上边框线 y={strip[1]:.1f}~{strip[3]:.1f}pt")
                fd, dst = tempfile.mkstemp(suffix=".pdf")
                os.close(fd)
                out.save(dst)
            finally:
                out.close()
            return dst, pages
        finally:
            src.close()


_ORIENT = _Orient()


# --------------------------------------------------------------------------- #
# PaddleOCR 3.x / PP-StructureV3
# --------------------------------------------------------------------------- #


class PaddleStructureEngine(Engine):
    """PaddleOCR 3.x 的 PP-StructureV3 版面解析流水线（GPU）。"""

    name = "pp-structure-v3"

    def __init__(self) -> None:
        self._pipeline = None
        self._init_error = ""
        self.disabled: list[str] = []

    def _ensure(self):
        if self._pipeline is not None:
            return self._pipeline
        if self._init_error:
            raise EngineError(self._init_error)
        try:
            import paddleocr
        except ImportError as exc:
            self._init_error = "未安装 paddleocr（pip install paddleocr）"
            raise EngineError(self._init_error) from exc
        self.version = getattr(paddleocr, "__version__", "?")
        if not hasattr(paddleocr, "PPStructureV3"):
            self._init_error = (f"paddleocr {self.version} 里没有 PPStructureV3，"
                                "需要 3.x；请确认安装的是 3.x 版本")
            raise EngineError(self._init_error)
        try:
            pipeline, error = self._construct(paddleocr)
            if pipeline is None:
                raise error
            self._pipeline = pipeline
        except Exception as exc:  # noqa: BLE001 - 模型下载 / 显存 / CUDA 都可能在这里炸
            hint = ""
            if "additional dependencies" in str(exc) or "DependencyError" in type(exc).__name__:
                hint = ("；缺 paddlex 的 ocr 依赖，补装："
                        'python -m pip install "paddlex[ocr]"')
            self._init_error = (f"PPStructureV3 初始化失败：{type(exc).__name__}: {exc}{hint}")
            raise EngineError(self._init_error) from exc
        return self._pipeline

    def _construct(self, paddleocr) -> tuple[object | None, Exception | None]:
        """带子模块开关构造流水线；参数不被接受就退回默认，绝不让引擎起不来。"""

        kwargs = dict(_DEFAULT_ENABLE)
        wanted = disabled_modules()
        kwargs.update({_MODULE_KWARGS[name]: False for name in wanted})   # 显式禁用优先
        try:
            self.disabled = wanted
            return paddleocr.PPStructureV3(**kwargs), None
        except (TypeError, ValueError) as exc:
            # 不同小版本对参数的处理不一样：paddlex 抛的是 ValueError（Unknown argument），
            # Python 原生是 TypeError。两种都要兜住——一个可选开关失效，
            # 绝不能让整条 OCR 链路失效（之前就是漏了 ValueError 把引擎搞挂的）。
            print(f"[engine] 本机版本不接受 {sorted(kwargs)}，改用默认配置：{exc}")
            self.disabled = []
        except Exception as exc:  # noqa: BLE001 - OOM / 模型下载失败等
            self.disabled = []
            return None, exc
        try:
            return paddleocr.PPStructureV3(), None
        except Exception as exc:  # noqa: BLE001
            return None, exc

    def available(self) -> tuple[bool, str]:
        try:
            self._ensure()
            return True, ""
        except EngineError as exc:
            return False, str(exc)

    def run(self, filename: str, data: bytes, dpi: int, max_pages: int) -> tuple[str, dict]:
        pipeline = self._ensure()
        original = _write_temp(filename, data)
        limited = original
        oriented = ""
        out_dir = tempfile.mkdtemp(prefix="ppstructure_")
        try:
            limited, truncated = _limit_pdf_pages(original, max_pages)
            oriented, rotated_pages = _ORIENT.apply(limited, dpi)
            result = pipeline.predict(input=oriented or limited)
            markdown = _collect_paddle_markdown(result, out_dir)
            meta = {"pages": _count_paddle_pages(result, markdown), "dpi": dpi,
                    "max_pages": max_pages}
            if truncated:
                meta["truncated"] = True
            if rotated_pages:
                meta["rotated_pages"] = rotated_pages
            return markdown, meta
        finally:
            for extra in {limited, oriented} - {original, ""}:
                _safe_unlink(extra)
            _safe_unlink(original)
            shutil.rmtree(out_dir, ignore_errors=True)


_PAGE_KEYS = ("page_index", "page_id", "page_no", "page_number")


def _item_page_index(item, fallback: int) -> int:
    """尽量取出这一页在 PDF 里的真实页号；拿不到就退回序号。

    顺序错乱是真实踩过的坑：源 PDF 页序正常（第 6 页是 1.1 定义、第 15 页是 12.2），
    但整份输出里 1.1 跑到了 76% 的位置。所以每页都打上标记，顺序对不对一眼可见。
    """

    data = getattr(item, "json", None)
    for source in (data.get("res") if isinstance(data, dict) else None, data, item):
        if not isinstance(source, dict) and source is not item:
            continue
        for key in _PAGE_KEYS:
            try:
                value = source.get(key) if isinstance(source, dict) else getattr(source, key, None)
            except Exception:  # noqa: BLE001
                continue
            if isinstance(value, int) and value >= 0:
                return value + 1          # Paddle 这边按 0 起算
    return fallback


def _natural_key(path: Path) -> list:
    """按文件名里的数字排，别用字典序。

    ``sorted()`` 会把 ``page_10.md`` 排在 ``page_2.md`` 前面——页数一多，输出顺序就整个
    错乱。这个坑以前埋在这儿，改用自然序。
    """

    return [int(part) if part.isdigit() else part
            for part in re.split(r"(\d+)", path.name)]


def _collect_paddle_markdown(result, out_dir: str) -> str:
    """从 PP-StructureV3 的结果对象里取 Markdown。

    PaddleOCR 3.x 各小版本的结果对象属性略有差异，这里按「先直接读、再落盘读」的顺序
    多路尝试，避免绑死某一个版本的 API。装好引擎后第一次跑通时，控制台会打印实际走到的
    分支，便于按真实版本收敛。
    """

    chunks: list[str] = []
    seen: list[int] = []
    items = result if isinstance(result, (list, tuple)) else [result]
    for index, item in enumerate(items, start=1):
        text = _paddle_item_markdown(item)
        if text:
            page = _item_page_index(item, index)
            seen.append(page)
            chunks.append(f"<!-- page {page} -->\n{text}")
    joined = "\n\n".join(c.strip() for c in chunks if c and c.strip())
    if joined:
        print(f"[engine] 结果对象直读成功，共 {len(chunks)} 段，页号 {seen[:25]}")
        return joined

    # 直读失败：让流水线把 Markdown 落盘，再把 .md 读回来。
    for item in items:
        saver = getattr(item, "save_to_markdown", None)
        if callable(saver):
            try:
                saver(save_path=out_dir)
            except Exception as exc:  # noqa: BLE001
                print(f"[engine] save_to_markdown 失败：{type(exc).__name__}: {exc}")
    md_files = sorted(Path(out_dir).rglob("*.md"), key=_natural_key)
    joined = "\n\n".join(p.read_text(encoding="utf-8", errors="ignore")
                         for p in md_files)
    if joined.strip():
        print(f"[engine] 落盘读取成功，共 {len(md_files)} 个 .md，顺序 "
              f"{[p.name for p in md_files][:20]}")
    return joined.strip()


def _paddle_item_markdown(item) -> str:
    for attr in ("markdown", "md", "text"):
        value = getattr(item, attr, None)
        if isinstance(value, str) and value.strip():
            return value
    for method in ("to_markdown", "get_markdown"):
        func = getattr(item, method, None)
        if callable(func):
            try:
                value = func()
            except Exception:  # noqa: BLE001
                continue
            if isinstance(value, str) and value.strip():
                return value
    data = getattr(item, "json", None)
    if isinstance(data, dict):
        return _markdown_from_layout_json(data)
    return ""


def _markdown_from_layout_json(data: dict) -> str:
    """兜底：从版面 JSON 里按阅读顺序拼纯文本（丢版面，但至少不空手而归）。"""

    lines: list[str] = []

    def walk(node) -> None:
        if isinstance(node, dict):
            content = node.get("content") or node.get("text")
            if isinstance(content, str) and content.strip():
                lines.append(content.strip())
            for key in ("layout_det_res", "overall_ocr_res", "parsing_res_list",
                        "table_res_list", "res", "boxes"):
                if key in node:
                    walk(node[key])
        elif isinstance(node, (list, tuple)):
            for child in node:
                walk(child)

    walk(data)
    return "\n".join(lines)


def _count_paddle_pages(result, markdown: str) -> int:
    items = result if isinstance(result, (list, tuple)) else [result]
    return len(items) if items else (1 if markdown.strip() else 0)


# --------------------------------------------------------------------------- #
# RapidOCR（CPU 兜底）
# --------------------------------------------------------------------------- #


class RapidOCREngine(Engine):
    """rapidocr-onnxruntime：CPU 也能跑，用来兜 CUDA 装不动的局面。"""

    name = "rapidocr"

    def __init__(self) -> None:
        self._engine = None
        self._init_error = ""

    def _ensure(self):
        if self._engine is not None:
            return self._engine
        if self._init_error:
            raise EngineError(self._init_error)
        module = None
        for candidate in ("rapidocr_onnxruntime", "rapidocr"):
            try:
                module = __import__(candidate, fromlist=["RapidOCR"])
                break
            except ImportError:
                continue
        if module is None:
            self._init_error = ("未安装 RapidOCR"
                                "（pip install rapidocr-onnxruntime）")
            raise EngineError(self._init_error)
        self.version = getattr(module, "__version__", "?")
        try:
            self._engine = module.RapidOCR()
        except Exception as exc:  # noqa: BLE001
            self._init_error = f"RapidOCR 初始化失败：{type(exc).__name__}: {exc}"
            raise EngineError(self._init_error) from exc
        return self._engine

    def available(self) -> tuple[bool, str]:
        try:
            self._ensure()
            return True, ""
        except EngineError as exc:
            return False, str(exc)

    def run(self, filename: str, data: bytes, dpi: int, max_pages: int) -> tuple[str, dict]:
        engine = self._ensure()
        ext = Path(filename).suffix.lower()
        pages: list[bytes] = []
        if ext in PDF_EXTS:
            src = _write_temp(filename, data)
            try:
                pages = _render_pdf_pages(src, dpi, max_pages)
            finally:
                _safe_unlink(src)
        else:
            pages = [data]

        texts: list[str] = []
        for index, blob in enumerate(pages, start=1):
            img = _write_temp(f"page{index}.png", blob)
            try:
                result, _elapsed = engine(img)
            finally:
                _safe_unlink(img)
            lines = [row[1] for row in (result or []) if len(row) > 1 and row[1]]
            if lines:
                texts.append(f"<!-- page {index} -->\n" + "\n".join(lines))
        return "\n\n".join(texts).strip(), {"pages": len(pages), "dpi": dpi,
                                            "max_pages": max_pages}


# --------------------------------------------------------------------------- #
# 选择与自检
# --------------------------------------------------------------------------- #


def _looks_like_pdf(name: str) -> bool:
    return Path(name).suffix.lower() in PDF_EXTS


def build_engine(preferred: str | None = None) -> Engine:
    """按配置挑一个引擎；``auto`` 优先 Paddle，装不上就退 Rapid。"""

    choice = (preferred or os.environ.get("COMPS_OCR_ENGINE", "auto")).strip().lower()
    if choice == "paddle":
        return PaddleStructureEngine()
    if choice in ("rapid", "rapidocr", "cpu"):
        return RapidOCREngine()
    return PaddleStructureEngine() if _paddle_importable() else RapidOCREngine()


def _paddle_importable() -> bool:
    try:
        import paddleocr  # noqa: F401
    except ImportError:
        return False
    return True


def sniff_kind(filename: str, data: bytes) -> str:
    """粗略判断上传内容类型，供上层做前置校验。"""

    ext = Path(filename).suffix.lower()
    if ext in PDF_EXTS or data[:4] == b"%PDF":
        return "pdf"
    if ext in IMAGE_EXTS:
        return "image"
    if zipfile.is_zipfile(io.BytesIO(data[:4096])) or re.match(
            rb"^PK\x03\x04", data[:4]):
        return "office-zip"
    return ext.lstrip(".") or "unknown"


def _safe_unlink(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass
