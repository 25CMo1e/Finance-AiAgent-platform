"""把本项目自己生成的图表 SVG 渲染成 PNG（供 Word / PDF 嵌入）。

只在「带 Pillow 的运行时」里执行（export.py 以子进程方式调用，通常就是
bundled Python）。之所以自己渲染而不用 qlmanage / Chrome：

- 图表 SVG 由 ``charts.py`` 生成，我们完全掌握它用到的图元
  （rect / line / text / circle / polyline），因此一个精简渲染器就够；
- 无外部依赖、无浏览器启动开销、结果稳定可复现。

用法：python _svg_render.py <in.svg> <out.png> [scale]
"""

from __future__ import annotations

import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

SVG_NS = "{http://www.w3.org/2000/svg}"

_CJK_FONTS = (
    "/System/Library/Fonts/Supplemental/Songti.ttc",
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
    "/Library/Fonts/Arial Unicode.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
)

_font_cache: dict[int, ImageFont.FreeTypeFont] = {}


def _font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    key = size * 2 + (1 if bold else 0)
    if key in _font_cache:
        return _font_cache[key]
    for path in _CJK_FONTS:
        if Path(path).exists():
            try:
                font = ImageFont.truetype(path, size, index=0)
                _font_cache[key] = font
                return font
            except OSError:
                continue
    font = ImageFont.load_default()
    _font_cache[key] = font  # type: ignore[assignment]
    return font  # type: ignore[return-value]


def _color(value: str | None, default=(0, 0, 0)) -> tuple[int, int, int]:
    if not value or value in ("none", "transparent"):
        return default
    text = value.strip().lstrip("#")
    if len(text) == 3:
        text = "".join(c * 2 for c in text)
    if len(text) != 6:
        return default
    try:
        return tuple(int(text[i:i + 2], 16) for i in (0, 2, 4))  # type: ignore[return-value]
    except ValueError:
        return default


def _number(value, default=0.0) -> float:
    if value is None:
        return default
    text = str(value).strip()
    if text.endswith("%"):
        return default  # 百分比尺寸在项目里只用于背景 rect，另外处理
    try:
        return float(text)
    except ValueError:
        return default


def _dashed_line(draw, x1, y1, x2, y2, color, dash=6.0, gap=4.0) -> None:
    total = ((x2 - x1) ** 2 + (y2 - y1) ** 2) ** 0.5
    if total <= 0:
        return
    ux, uy = (x2 - x1) / total, (y2 - y1) / total
    pos = 0.0
    while pos < total:
        end = min(pos + dash, total)
        draw.line([(x1 + ux * pos, y1 + uy * pos), (x1 + ux * end, y1 + uy * end)],
                  fill=color, width=1)
        pos = end + gap


def render(svg_path: str, out_path: str, scale: int = 2) -> dict:
    root = ET.parse(svg_path).getroot()
    width = int(_number(root.get("width"), 720))
    height = int(_number(root.get("height"), 400))
    image = Image.new("RGB", (width * scale, height * scale), (255, 255, 255))
    draw = ImageDraw.Draw(image)

    for node in root.iter():
        tag = node.tag.replace(SVG_NS, "")
        if tag == "rect":
            x, y = _number(node.get("x")), _number(node.get("y"))
            w = node.get("width") or "0"
            h = node.get("height") or "0"
            # 背景矩形用 100% 表示 → 铺满整图
            box_w = width if w.endswith("%") else _number(w)
            box_h = height if h.endswith("%") else _number(h)
            fill = _color(node.get("fill"), (255, 255, 255))
            radius = _number(node.get("rx"), 0) * scale
            box = [x * scale, y * scale, (x + box_w) * scale, (y + box_h) * scale]
            if radius:
                draw.rounded_rectangle(box, radius=radius, fill=fill)
            else:
                draw.rectangle(box, fill=fill)
        elif tag == "line":
            x1, y1 = _number(node.get("x1")) * scale, _number(node.get("y1")) * scale
            x2, y2 = _number(node.get("x2")) * scale, _number(node.get("y2")) * scale
            color = _color(node.get("stroke"), (150, 150, 150))
            if node.get("stroke-dasharray"):
                _dashed_line(draw, x1, y1, x2, y2, color)
            else:
                draw.line([(x1, y1), (x2, y2)], fill=color,
                          width=int(max(1, _number(node.get("stroke-width"), 1)) * scale / 2))
        elif tag == "circle":
            cx, cy = _number(node.get("cx")) * scale, _number(node.get("cy")) * scale
            r = _number(node.get("r")) * scale
            fill = _color(node.get("fill"), (26, 115, 232))
            opacity = _number(node.get("fill-opacity"), 1.0)
            if opacity < 1.0:
                fill = tuple(int(c * opacity + 255 * (1 - opacity)) for c in fill)  # type: ignore[assignment]
            outline = _color(node.get("stroke")) if node.get("stroke") else None
            draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=fill, outline=outline)
        elif tag == "polyline":
            points = [
                (float(px) * scale, float(py) * scale)
                for px, py in (p.split(",") for p in (node.get("points") or "").split())
                if len(p) == 2
            ]
            if len(points) >= 2:
                draw.line(points, fill=_color(node.get("stroke"), (47, 79, 216)),
                          width=int(max(1, _number(node.get("stroke-width"), 2)) * scale / 2),
                          joint="curve")
        elif tag == "text":
            text = "".join(node.itertext())
            if not text.strip():
                continue
            size = int(_number(node.get("font-size"), 11) * scale)
            font = _font(size, bold=str(node.get("font-weight") or "") in ("600", "700", "bold"))
            anchor = {"middle": "ms", "end": "rs"}.get(node.get("text-anchor") or "", "ls")
            draw.text((_number(node.get("x")) * scale, _number(node.get("y")) * scale),
                      text, font=font, fill=_color(node.get("fill"), (32, 33, 36)), anchor=anchor)

    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    image.save(out, "PNG", optimize=True)
    return {"path": str(out), "width": width, "height": height,
            "bytes": out.stat().st_size, "scale": scale}


def main() -> int:
    scale = int(sys.argv[3]) if len(sys.argv) > 3 else 2
    result = render(sys.argv[1], sys.argv[2], scale)
    print(f"ok {result['width']}x{result['height']} {result['bytes']}B")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
