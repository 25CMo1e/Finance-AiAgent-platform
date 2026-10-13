"""Minimal, dependency-free Markdown -> HTML renderer for the GUI.

It intentionally supports only the subset of Markdown that the comps reports
actually use (headings, paragraphs, bold/italic/inline code, links, images,
blockquotes, rules, bullet/numbered lists and pipe tables with alignment) so
the GUI stays runnable with nothing but the Python standard library.

``render`` accepts an optional ``image_resolver`` so callers can substitute an
``![](...)`` reference with custom HTML (the GUI uses it to inline the SVG
charts directly into the page instead of serving extra requests).
"""

from __future__ import annotations

import html
import re
from typing import Callable, Optional

_FENCE = re.compile(r"^\s*(```|~~~)\s*(\S*)\s*$")
_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_HR = re.compile(r"^\s*(?:-{3,}|\*{3,}|_{3,})\s*$")
_BULLET = re.compile(r"^(\s*)[-*+]\s+(.*)$")
_ORDERED = re.compile(r"^(\s*)(\d+)[.)]\s+(.*)$")
_QUOTE = re.compile(r"^\s*>\s?(.*)$")
_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)*\|?\s*$")

_CODE = re.compile(r"`([^`]+)`")
_IMAGE = re.compile(r"!\[([^\]]*)\]\(\s*([^)\s]+)(?:\s+\"([^\"]*)\")?\s*\)")
_LINK = re.compile(r"\[([^\]]+)\]\(\s*([^)\s]+)(?:\s+\"([^\"]*)\")?\s*\)")
_BOLD = re.compile(r"\*\*(.+?)\*\*", re.S)
_STRIKE = re.compile(r"~~(.+?)~~", re.S)
_ITALIC = re.compile(r"(?<![*\w])\*(?!\s)([^*\n]+?)(?<!\s)\*(?!\*)")
_AUTOLINK = re.compile(r"(?<![\"'=])\b(https?://[^\s<>()]+)")

_SLUG_KEEP = re.compile(r"[^\w\u4e00-\u9fff]+")


def _escape(text: str) -> str:
    return html.escape(text, quote=False)


def slugify(text: str) -> str:
    plain = re.sub(r"[*`~\[\]]", "", text).strip()
    slug = _SLUG_KEEP.sub("-", plain).strip("-").lower()
    return slug or "section"


def _inline(text: str, image_resolver: Optional[Callable[[str, str], str]] = None) -> str:
    """Render inline Markdown on an already-block-parsed line."""

    placeholders: list[str] = []

    def _stash(rendered: str) -> str:
        placeholders.append(rendered)
        return f"\x00{len(placeholders) - 1}\x00"

    def _image(m: re.Match) -> str:
        alt, src, title = m.group(1), m.group(2), m.group(3) or ""
        if image_resolver is not None:
            return _stash(image_resolver(src, alt))
        title_attr = f' title="{html.escape(title, quote=True)}"' if title else ""
        return _stash(
            f'<img src="{html.escape(src, quote=True)}" alt="{html.escape(alt, quote=True)}"{title_attr}>'
        )

    out = _escape(text)
    # Stashed HTML must survive escaping, so run code spans first on raw text.
    out = _CODE.sub(lambda m: _stash(f"<code>{_escape(m.group(1))}</code>"), out)
    out = _IMAGE.sub(_image, out)
    out = _LINK.sub(
        lambda m: f'<a href="{html.escape(m.group(2), quote=True)}"'
        + (f' title="{html.escape(m.group(3), quote=True)}"' if m.group(3) else "")
        + f">{m.group(1)}</a>",
        out,
    )
    out = _BOLD.sub(r"<strong>\1</strong>", out)
    out = _STRIKE.sub(r"<del>\1</del>", out)
    out = _ITALIC.sub(r"<em>\1</em>", out)
    out = _AUTOLINK.sub(lambda m: f'<a href="{m.group(1)}">{m.group(1)}</a>', out)

    for i, rendered in enumerate(placeholders):
        out = out.replace(f"\x00{i}\x00", rendered)
    return out


def _split_row(line: str) -> list[str]:
    line = line.strip()
    if line.startswith("|"):
        line = line[1:]
    if line.endswith("|"):
        line = line[:-1]
    return [c.strip() for c in line.split("|")]


def _alignments(sep_line: str) -> list[str]:
    out = []
    for cell in _split_row(sep_line):
        left, right = cell.startswith(":"), cell.endswith(":")
        out.append("center" if left and right else "right" if right else "left")
    return out


def _render_table(lines: list[str], idx: int, inline) -> tuple[str, int]:
    header = _split_row(lines[idx])
    align = _alignments(lines[idx + 1])
    rows: list[tuple[str, object]] = []
    j = idx + 2
    while j < len(lines):
        stripped = lines[j].strip()
        if not stripped:
            break
        if "|" in stripped:
            rows.append(("row", _split_row(lines[j])))
            j += 1
            continue
        # A line without pipes that is directly followed by table rows is a
        # group/label row (the reports use "**核心可比 · 云数据平台**" to split
        # one logical table into layers) - keep it inside the table.
        following = lines[j + 1].strip() if j + 1 < len(lines) else ""
        if "|" in following:
            rows.append(("label", stripped))
            j += 1
            continue
        break

    def cells(cells_in: list[str], tag: str) -> str:
        parts = []
        for k, cell in enumerate(cells_in):
            a = align[k] if k < len(align) else "left"
            style = "" if a == "left" else f' style="text-align:{a}"'
            parts.append(f"<{tag}{style}>{inline(cell)}</{tag}>")
        return "".join(parts)

    head = f"<thead><tr>{cells(header, 'th')}</tr></thead>"
    body_parts = []
    for kind, payload in rows:
        if kind == "label":
            body_parts.append(
                f'<tr class="group-row"><td colspan="{len(header)}">{inline(payload)}</td></tr>'
            )
        else:
            body_parts.append(f"<tr>{cells(payload, 'td')}</tr>")
    body = "".join(body_parts)
    return f'<div class="table-wrap"><table>{head}<tbody>{body}</tbody></table></div>', j


def render(markdown_text: str, image_resolver: Optional[Callable[[str, str], str]] = None) -> str:
    """Convert a comps report to HTML (body fragment, no <html> wrapper)."""

    def inline(text: str) -> str:
        return _inline(text, image_resolver)

    lines = markdown_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    html_parts: list[str] = []
    para: list[str] = []
    used_slugs: dict[str, int] = {}

    def flush_para() -> None:
        if para:
            # Reports are authored one-thought-per-line, so a soft line break in
            # the source is rendered as a real line break instead of a space.
            rendered = [inline(x.strip()) for x in para if x.strip()]
            if rendered:
                html_parts.append("<p>" + "<br>\n".join(rendered) + "</p>")
            para.clear()

    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()

        if not stripped:
            flush_para()
            i += 1
            continue

        fence = _FENCE.match(line)
        if fence:
            flush_para()
            marker, lang = fence.group(1), fence.group(2)
            block: list[str] = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith(marker):
                block.append(lines[i])
                i += 1
            i += 1
            code = _escape("\n".join(block))
            cls = f' class="language-{html.escape(lang, quote=True)}"' if lang else ""
            html_parts.append(f"<pre><code{cls}>{code}</code></pre>")
            continue

        heading = _HEADING.match(line)
        if heading:
            flush_para()
            level = len(heading.group(1))
            text = heading.group(2)
            slug = slugify(text)
            if slug in used_slugs:
                used_slugs[slug] += 1
                slug = f"{slug}-{used_slugs[slug]}"
            else:
                used_slugs[slug] = 0
            html_parts.append(f'<h{level} id="{slug}">{inline(text)}</h{level}>')
            i += 1
            continue

        if _HR.match(line) and "|" not in line:
            flush_para()
            html_parts.append("<hr>")
            i += 1
            continue

        if "|" in line and i + 1 < len(lines) and _TABLE_SEP.match(lines[i + 1]) and "|" in lines[i + 1]:
            flush_para()
            table_html, i = _render_table(lines, i, inline)
            html_parts.append(table_html)
            continue

        if _QUOTE.match(line):
            flush_para()
            block = []
            while i < len(lines) and _QUOTE.match(lines[i]):
                block.append(_QUOTE.match(lines[i]).group(1))
                i += 1
            inner = render("\n".join(block), image_resolver).strip()
            html_parts.append(f"<blockquote>{inner}</blockquote>")
            continue

        if _BULLET.match(line) or _ORDERED.match(line):
            flush_para()
            ordered = bool(_ORDERED.match(line))
            items: list[str] = []
            while i < len(lines):
                m_b = _BULLET.match(lines[i])
                m_o = _ORDERED.match(lines[i])
                if ordered and m_o:
                    items.append(inline(m_o.group(3)))
                elif not ordered and m_b:
                    items.append(inline(m_b.group(2)))
                elif lines[i].strip() and not _BULLET.match(lines[i]) and not _ORDERED.match(lines[i]):
                    # Lazy continuation of the previous list item.
                    if items:
                        items[-1] += " " + inline(lines[i].strip())
                else:
                    break
                i += 1
            tag = "ol" if ordered else "ul"
            body = "".join(f"<li>{item}</li>" for item in items)
            html_parts.append(f"<{tag}>{body}</{tag}>")
            continue

        para.append(line)
        i += 1

    flush_para()
    return "\n".join(html_parts)
