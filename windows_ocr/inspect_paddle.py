"""探查本机 paddleocr 版本下 PP-StructureV3 的返回结构。

用法：
    python inspect_paddle.py <文件路径>

不同小版本的 PPStructureV3 结果对象属性名会变（``markdown`` / ``md`` / ``save_to_markdown``
…），engines.py 里的取值逻辑是按「多路尝试」写的。跑一次这个脚本，把输出贴回来，
就能把取值逻辑收敛到实际装到的版本上，不用靠猜。

注意：第一次运行会联网下载版面/表格/OCR 模型权重。
"""

from __future__ import annotations

import sys
import traceback


def _preview(value, limit: int = 300) -> str:
    text = value if isinstance(value, str) else repr(value)
    text = text.replace("\n", "\\n")
    return text[:limit] + ("…" if len(text) > limit else "")


def describe(item, index: int) -> None:
    print(f"\n--- result[{index}] ---")
    print("type:", type(item).__module__ + "." + type(item).__name__)

    candidates = ("markdown", "md", "text", "json", "res", "boxes",
                  "parsing_res_list", "layout_det_res", "overall_ocr_res")
    for attr in candidates:
        if not hasattr(item, attr):
            print(f"  {attr:18s} : 无")
            continue
        value = getattr(item, attr)
        if callable(value):
            print(f"  {attr:18s} : callable")
            continue
        kind = type(value).__name__
        size = len(value) if hasattr(value, "__len__") else "-"
        print(f"  {attr:18s} : {kind} (len={size}) {_preview(value)}")

    methods = [m for m in dir(item) if m.startswith(("save_to", "to_", "get_"))
               and callable(getattr(item, m, None))]
    print("  可用方法        :", ", ".join(methods) or "无")


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__)
        return 2
    path = argv[1]

    try:
        from paddleocr import PPStructureV3
    except ImportError as exc:
        print("导入 paddleocr 失败：", exc)
        return 1

    print("构建 PPStructureV3（首次会下载模型）…")
    pipeline = PPStructureV3()
    print("开始预测：", path)
    try:
        result = pipeline.predict(input=path)
    except Exception:  # noqa: BLE001 - 诊断脚本，把完整栈打出来更有用
        traceback.print_exc()
        return 1

    print("\n返回类型：", type(result).__name__)
    items = result if isinstance(result, (list, tuple)) else [result]
    print("结果条数：", len(items))
    for index, item in enumerate(items):
        describe(item, index)

    first = items[0] if items else None
    if first is not None and hasattr(first, "save_to_markdown"):
        try:
            first.save_to_markdown(save_path="inspect_out")
            print("\nsave_to_markdown 成功，已写入 inspect_out\\")
        except Exception:  # noqa: BLE001
            print("\nsave_to_markdown 调用失败：")
            traceback.print_exc()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
