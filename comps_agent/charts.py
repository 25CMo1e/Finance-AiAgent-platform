"""Dependency-free SVG chart generation.

Charts are emitted as standalone ``.svg`` files so they can be embedded in a
Markdown report or opened directly in a browser. This keeps the agent runnable
without matplotlib/pandas.
"""

from __future__ import annotations

from pathlib import Path


def _svg(width: int, height: int, body: str) -> str:
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" font-family="-apple-system,Segoe UI,Helvetica,Arial,sans-serif">'
        f'<rect width="100%" height="100%" fill="#ffffff"/>'
        f"{body}</svg>"
    )


def _empty_chart(out: Path, message: str) -> Path:
    body = (
        '<text x="360" y="180" font-size="14" fill="#5f6368" '
        f'text-anchor="middle">{_escape(message)}</text>'
    )
    out.write_text(_svg(720, 240, body), encoding="utf-8")
    return out


def _h_bar_chart(
    labels: list[str],
    series: list[tuple[str, list[float], str]],
    *,
    width: int = 720,
    bar_h: int = 22,
    gap: int = 6,
    left: int = 150,
    top: int = 40,
    x_max: float | None = None,
    ref_line: float | None = None,
) -> str:
    n = len(labels)
    group_h = bar_h * len(series) + gap
    chart_h = top + 10 + n * (group_h + gap)
    height = chart_h + 40

    if x_max is None:
        all_vals = [v for _, vals, _ in series for v in vals]
        x_max = max(all_vals) * 1.12
    plot_w = width - left - 60

    parts = []
    # Reference line
    if ref_line is not None:
        x = left + plot_w * (ref_line / x_max)
        parts.append(
            f'<line x1="{x:.1f}" y1="{top - 8}" x2="{x:.1f}" y2="{height - 40}" '
            f'stroke="#9aa0a6" stroke-dasharray="4 4"/>'
        )
        parts.append(
            f'<text x="{x:.1f}" y="{top - 14}" font-size="10" fill="#5f6368" '
            f'text-anchor="middle">{ref_line:g}</text>'
        )

    for i, label in enumerate(labels):
        y0 = top + i * (group_h + gap)
        parts.append(
            f'<text x="{left - 8}" y="{y0 + group_h / 2 + 4}" font-size="11" '
            f'fill="#202124" text-anchor="end">{label}</text>'
        )
        for j, (_, vals, color) in enumerate(series):
            v = vals[i]
            w = plot_w * (v / x_max)
            y = y0 + j * bar_h
            parts.append(
                f'<rect x="{left}" y="{y}" width="{w:.1f}" height="{bar_h - 2}" '
                f'fill="{color}" rx="2"/>'
            )
            parts.append(
                f'<text x="{left + w + 4:.1f}" y="{y + bar_h / 2 + 4}" font-size="10" '
                f'fill="#202124">{v:.1f}</text>'
            )

    # Legend
    lx = left
    for name, _, color in series:
        parts.append(f'<rect x="{lx}" y="{height - 22}" width="10" height="10" fill="{color}"/>')
        parts.append(
            f'<text x="{lx + 14}" y="{height - 13}" font-size="10" fill="#202124">{name}</text>'
        )
        lx += 20 + len(name) * 6 + 24

    return _svg(width, height, "".join(parts))


def valuation_bars(rows: list[dict], out: Path) -> Path:
    """Chart 1: EV/Revenue vs EV/Gross Profit for the public comp set."""

    rows = [
        r
        for r in rows
        if r["group"] in ("core", "adjacent")
        and r["ev_revenue"] is not None
        and r["ev_gross_profit"] is not None
    ]
    if not rows:
        return _empty_chart(out, "无可用于估值图的 EV 倍数数据")
    labels = [f"{r['name']}" for r in rows]
    series = [
        ("EV / Revenue", [r["ev_revenue"] for r in rows], "#1a73e8"),
        ("EV / Gross Profit", [r["ev_gross_profit"] for r in rows], "#ea4335"),
    ]
    body = _h_bar_chart(labels, series, x_max=None)
    out.write_text(body, encoding="utf-8")
    return out


def rule_of_40_bars(rows: list[dict], out: Path) -> Path:
    """Chart 2: Rule of 40 decomposition (growth + margin, ref line at 40)."""

    rows = [
        r
        for r in rows
        if r["group"] in ("core", "adjacent")
        and r["growth"] is not None
        and r["op_margin"] is not None
    ]
    if not rows:
        return _empty_chart(out, "缺少营收增速或营业利润率数据")
    labels = [r["name"] for r in rows]
    series = [
        ("营收同比增速", [r["growth"] for r in rows], "#174ea6"),
        ("Non-GAAP 营业利润率", [r["op_margin"] for r in rows], "#aecbfa"),
    ]
    body = _h_bar_chart(labels, series, x_max=170, ref_line=40)
    out.write_text(body, encoding="utf-8")
    return out


def growth_valuation_bubble(rows: list[dict], out: Path) -> Path:
    """Chart 3: growth-valuation scatter (log y-axis, bubble = market cap)."""

    rows = [
        r
        for r in rows
        if r["group"] in ("core", "adjacent")
        and r["growth"]
        and r["ev_revenue"] is not None
        and r["market_cap"] is not None
    ]
    if not rows:
        return _empty_chart(out, "缺少增速、EV/Revenue 或市值数据")
    import math

    width, height = 720, 460
    left, top, right, bottom = 70, 40, 660, 390
    x_min, x_max = 0, 100
    y_min, y_max = 1.0, 100.0
    x_max_lbl = 100

    def _x(v):
        return left + (v - x_min) / (x_max - x_min) * (right - left)

    def _y(v):
        ly = math.log10(y_min)
        hy = math.log10(y_max)
        lv = math.log10(max(v, y_min))
        return bottom - (lv - ly) / (hy - ly) * (bottom - top)

    parts = []
    # axes
    parts.append(f'<line x1="{left}" y1="{bottom}" x2="{right}" y2="{bottom}" stroke="#9aa0a6"/>')
    parts.append(f'<line x1="{left}" y1="{top}" x2="{left}" y2="{bottom}" stroke="#9aa0a6"/>')
    for t in [0, 20, 30, 40, 60, 80, 100]:
        parts.append(f'<text x="{_x(t):.1f}" y="{bottom + 18}" font-size="10" fill="#5f6368" text-anchor="middle">{t}%</text>')
    for t in [1, 2, 5, 10, 20, 50, 100]:
        yy = _y(t)
        parts.append(f'<text x="{left - 8}" y="{yy + 4}" font-size="10" fill="#5f6368" text-anchor="end">{t:.0f}x</text>')
        parts.append(f'<line x1="{left}" y1="{yy:.1f}" x2="{right}" y2="{yy:.1f}" stroke="#f1f3f4"/>')
    # reference: 30% / 20x
    parts.append(f'<line x1="{_x(30):.1f}" y1="{top}" x2="{_x(30):.1f}" y2="{bottom}" stroke="#9aa0a6" stroke-dasharray="4 4"/>')
    parts.append(f'<line x1="{left}" y1="{_y(20):.1f}" x2="{right}" y2="{_y(20):.1f}" stroke="#9aa0a6" stroke-dasharray="4 4"/>')

    max_cap = max(r["market_cap"] or 0 for r in rows) or 1
    for r in rows:
        size = 8 + 40 * (r["market_cap"] / max_cap)
        cx, cy = _x(r["growth"]), _y(r["ev_revenue"])
        parts.append(
            f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{size:.1f}" fill="#1a73e8" fill-opacity="0.55" stroke="#174ea6"/>'
        )
        parts.append(
            f'<text x="{cx:.1f}" y="{cy - size - 3:.1f}" font-size="11" fill="#202124" text-anchor="middle">{r["name"]}</text>'
        )

    parts.append(f'<text x="{width - 70}" y="{top + 14}" font-size="11" fill="#5f6368" text-anchor="end">横轴：最新单季营收同比增速；纵轴：EV/LTM Revenue（对数）；气泡面积 = 市值</text>')
    out.write_text(_svg(width, height, "".join(parts)), encoding="utf-8")
    return out


# --------------------------------------------------------------------------- #
# 通用图表（工具 make_chart 的后端）：横向柱状图 / 折线图
# --------------------------------------------------------------------------- #

DEFAULT_COLORS = ("#2f4fd8", "#e8710a", "#0f8a5f", "#b91c1c", "#7c3aed", "#0891b2")


def _with_title(svg: str, title: str) -> str:
    """把标题插到图表上方（各图表默认 top=40，标题放 y=22 不会重叠）。"""

    if not title:
        return svg
    text = (
        f'<text x="14" y="24" font-size="14" font-weight="600" fill="#16181d">'
        f'{_escape(title)}</text>'
    )
    return svg.replace("</svg>", text + "</svg>")


def _escape(text) -> str:
    return (
        str(text)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def generic_bar_svg(
    labels: list[str],
    series: list[tuple[str, list[float]]],
    *,
    title: str = "",
    ref_line: float | None = None,
    x_max: float | None = None,
) -> str:
    """生成通用横向柱状图 SVG：labels 为类别，series 为 [(系列名, 数值列表), ...]。"""

    colored = [
        (name, list(values), DEFAULT_COLORS[i % len(DEFAULT_COLORS)])
        for i, (name, values) in enumerate(series)
    ]
    svg = _h_bar_chart(list(labels), colored, ref_line=ref_line, x_max=x_max)
    return _with_title(svg, title)


def generic_bar(
    labels: list[str],
    series: list[tuple[str, list[float]]],
    out: Path,
    *,
    title: str = "",
    ref_line: float | None = None,
    x_max: float | None = None,
) -> Path:
    """通用横向柱状图：labels 为类别，series 为 [(系列名, 数值列表), ...]。"""

    svg = generic_bar_svg(
        labels, series, title=title, ref_line=ref_line, x_max=x_max)
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(svg, encoding="utf-8")
    return out


def generic_line(
    labels: list[str],
    series: list[tuple[str, list[float]]],
    out: Path,
    *,
    title: str = "",
    width: int = 720,
    height: int = 340,
    left: int = 60,
    top: int = 50,
) -> Path:
    """通用折线图（多系列）。"""

    n = len(labels)
    plot_w = width - left - 40
    plot_h = height - top - 60
    values = [v for _, vals in series for v in vals if v is not None]
    hi = max(values) if values else 1.0
    lo = min(0.0, min(values) if values else 0.0)
    span = (hi - lo) or 1.0

    def x_at(index: int) -> float:
        return left + (plot_w * index / (n - 1) if n > 1 else plot_w / 2)

    def y_at(value: float) -> float:
        return top + plot_h - plot_h * ((value - lo) / span)

    parts: list[str] = []
    # 横向网格 + 刻度
    for step in range(5):
        value = lo + span * step / 4
        y = y_at(value)
        parts.append(
            f'<line x1="{left}" y1="{y:.1f}" x2="{left + plot_w}" y2="{y:.1f}" '
            f'stroke="#e3e6ea"/>'
        )
        parts.append(
            f'<text x="{left - 6}" y="{y + 4:.1f}" font-size="10" fill="#5f6368" '
            f'text-anchor="end">{value:g}</text>'
        )
    # 类目轴
    for index, label in enumerate(labels):
        parts.append(
            f'<text x="{x_at(index):.1f}" y="{top + plot_h + 18}" font-size="10" '
            f'fill="#202124" text-anchor="middle">{_escape(label)}</text>'
        )
    # 折线 + 数据点
    for i, (name, vals) in enumerate(series):
        color = DEFAULT_COLORS[i % len(DEFAULT_COLORS)]
        points = " ".join(
            f"{x_at(idx):.1f},{y_at(val):.1f}" for idx, val in enumerate(vals) if val is not None
        )
        if points:
            parts.append(
                f'<polyline points="{points}" fill="none" stroke="{color}" stroke-width="2"/>'
            )
        for idx, val in enumerate(vals):
            if val is None:
                continue
            parts.append(
                f'<circle cx="{x_at(idx):.1f}" cy="{y_at(val):.1f}" r="3" fill="{color}"/>'
            )
    # 图例
    lx = left
    for i, (name, _) in enumerate(series):
        color = DEFAULT_COLORS[i % len(DEFAULT_COLORS)]
        parts.append(f'<rect x="{lx}" y="{height - 26}" width="10" height="10" fill="{color}"/>')
        parts.append(
            f'<text x="{lx + 14}" y="{height - 17}" font-size="10" fill="#202124">'
            f'{_escape(name)}</text>'
        )
        lx += 20 + len(str(name)) * 7 + 22

    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(_with_title(_svg(width, height, "".join(parts)), title), encoding="utf-8")
    return out
