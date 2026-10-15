"""探测：能不能单独调用方向分类模型，拿到页面的旋转角度。

为什么需要它
------------
PP-StructureV3 内部的方向模块**会在工作**（实测：一张 180° 倒置的正文页，41 行里
只有 3 个标点不同，其余逐字读对——没有方向纠正是做不到的），但它纠正后的坐标系
**没有传给表格结构那一步**：表格的单元格顺序仍然按原始朝向计算。

所以我们要在**送进流水线之前**自己把页面转正——而前提是能单独拿到"转多少度"这个数。
这个脚本就是在真机上确认这件事：依次尝试几种入口，把能用的那个和它的返回结构打印出来。

用法（在 windows_ocr 目录下，.venv 已激活）：

    python probe_orientation.py "E:\\path\\to\\某页.pdf" [页码]

脚本只读文件、只打印信息，不写盘、不上传、不改任何配置。
"""

from __future__ import annotations

import sys
import traceback
from pathlib import Path


def render(path: str, pno: int, rotate: int = 0):
    """把某一页渲染成 PNG 字节；rotate 是像素级旋转（0/90/180/270）。"""

    try:
        import pymupdf as fitz          # 新版包名，老写法会打 deprecation 警告
    except ImportError:
        import fitz

    doc = fitz.open(path)
    try:
        page = doc[pno - 1]
        zoom = 200 / 72.0                       # 200 DPI，和服务的默认值一致
        matrix = fitz.Matrix(zoom, zoom)
        if rotate:
            matrix = matrix.prerotate(rotate)   # 先在光栅层旋转，等价于"把图转正/转歪"
        pix = page.get_pixmap(matrix=matrix, alpha=False)
        return pix.tobytes("png")
    finally:
        doc.close()


def describe(result, depth: int = 0) -> None:
    """把一个预测结果的结构摊开，便于判断怎么取角度。"""

    pad = "      " + "  " * depth
    print(f"{pad}类型 : {type(result).__name__}")
    if isinstance(result, (list, tuple)):
        print(f"{pad}条数 : {len(result)}")
        for item in result[:3]:
            describe(item, depth + 1)
        return
    for attr in ("json", "res", "label_names", "scores", "class_ids",
                 "label", "score", "input_path"):
        if hasattr(result, attr):
            value = getattr(result, attr)
            if callable(value):
                try:
                    value = value()
                except Exception as exc:  # noqa: BLE001
                    value = f"<调用失败 {type(exc).__name__}>"
            print(f"{pad}{attr:12s}: {str(value)[:220]}")
    names = [n for n in dir(result) if not n.startswith("_")]
    if names:
        print(f"{pad}可用属性 : {', '.join(names[:26])}")


def try_entry(label: str, build):
    """尝试一个入口；成功就打印结果结构并返回 True。"""

    print(f"\n  [{label}]")
    try:
        model = build()
    except Exception as exc:  # noqa: BLE001
        print(f"      构造失败：{type(exc).__name__}: {exc}")
        return None
    print("      构造成功 :", type(model).__name__)
    return model


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 2
    pdf = argv[0]
    pno = int(argv[1]) if len(argv) > 1 else 1
    if not Path(pdf).exists():
        print("[错误] 找不到文件：", pdf)
        return 1

    print(f"目标：{Path(pdf).name} 第 {pno} 页")
    print("\n=== 1. 看看 paddleocr / paddlex 里有哪些方向相关的入口 ===")
    for mod_name in ("paddleocr", "paddlex"):
        try:
            mod = __import__(mod_name)
        except ImportError as exc:
            print(f"  {mod_name}: 导入失败 {exc}")
            continue
        names = [n for n in dir(mod)
                 if any(k in n.lower() for k in ("orient", "docimg", "unwarp"))]
        print(f"  {mod_name}: {names or '（没有匹配的名字）'}")

    print("\n=== 2. 渲染两版图：原样、像素级转 90° ===")
    upright = render(pdf, pno, 0)
    turned = render(pdf, pno, 90)
    print(f"  原样 {len(upright)/1024:.0f} KB，转 90° {len(turned)/1024:.0f} KB")

    print("\n=== 3. 尝试几个可能的入口 ===")
    model = None
    attempts = [
        ("paddleocr.DocImgOrientationClassification()",
         lambda: __import__("paddleocr").DocImgOrientationClassification()),
        ("paddlex.create_model('PP-LCNet_x1_0_doc_ori')",
         lambda: __import__("paddlex").create_model("PP-LCNet_x1_0_doc_ori")),
        ("paddleocr.TextImageOrientationClassification()",
         lambda: __import__("paddleocr").TextImageOrientationClassification()),
    ]
    for label, build in attempts:
        model = try_entry(label, build)
        if model is not None:
            break

    if model is None:
        print("\n[结论] 三个入口都没构造成功。把上面的报错原文发回来，我据此换写法。")
        return 1

    print("\n=== 4. 用构造成功的模型跑这两版图 ===")
    for label, blob in (("原样", upright), ("像素转 90°", turned)):
        print(f"\n  --- {label} ---")
        try:
            result = model.predict(blob)
            if hasattr(result, "__iter__") and not isinstance(
                    result, (list, tuple, dict, str, bytes)):
                result = list(result)       # predict 返回的是生成器，先摊开
            describe(result)
        except Exception:  # noqa: BLE001
            print("      预测失败：")
            traceback.print_exc()

    print("\n[提示] 如果两版的 label/class_id 不同，说明模型确实在判断方向，")
    print("       那我们要的就是那个数：把输出发回来即可。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
