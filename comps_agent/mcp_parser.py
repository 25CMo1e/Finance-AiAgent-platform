"""Normalization helpers for the text response format used by iFinD MCP."""

from __future__ import annotations

import json
import re
from typing import Any


_EMPTY = {"", "-", "--", "None", "null", "N/A", "n/a"}
_UNIT_FACTORS = {
    "万亿": 1e12,
    "千万": 1e7,
    "百万": 1e6,
    "万": 1e4,
    "亿": 1e8,
}
_QUANTITY = re.compile(
    r"^\s*([+-]?(?:\d[\d,]*\.?\d*|\.\d+))\s*(万亿|千万|百万|万|亿)?\s*$"
)


def _json_or_text(text: str):
    text = (text or "").strip()
    if not text:
        return ""
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return text


def unwrap_mcp_result(result: dict) -> dict:
    """Unwrap an MCP SDK result into the JSON object returned by the tool.

    MCP returns ``result.content[*].text``. The iFinD service places a second
    JSON document inside that text. Keep malformed text visible instead of
    silently discarding the provider response.
    """

    if not isinstance(result, dict):
        return {"value": result}
    data = result.get("data") if isinstance(result.get("data"), dict) else result
    inner = data.get("result") if isinstance(data, dict) else None
    content = inner.get("content") if isinstance(inner, dict) else None
    if isinstance(content, list):
        texts = [
            item.get("text", "")
            for item in content
            if isinstance(item, dict) and item.get("type") == "text"
        ]
        if len(texts) == 1:
            parsed = _json_or_text(texts[0])
            if isinstance(parsed, dict):
                parsed.setdefault("_mcp_raw", result)
                return parsed
            return {"text": texts[0], "_mcp_raw": result}
        if texts:
            parsed = [_json_or_text(text) for text in texts]
            return {"content": parsed, "_mcp_raw": result}
    return result


def _cells(line: str) -> list[str]:
    return [part.strip() for part in line.strip().strip("|").split("|")]


def _is_separator(cells: list[str]) -> bool:
    return bool(cells) and all(
        re.fullmatch(r":?-{3,}:?", (cell or "").strip()) for cell in cells
    )


def parse_markdown_tables(text: str) -> list[list[dict]]:
    """Parse every pipe table in order, preserving each table's headers."""

    lines = (text or "").splitlines()
    tables: list[list[dict]] = []
    index = 0
    while index < len(lines):
        if not lines[index].lstrip().startswith("|"):
            index += 1
            continue

        block = []
        while index < len(lines) and lines[index].lstrip().startswith("|"):
            block.append(lines[index].strip())
            index += 1
        if len(block) < 2:
            continue

        header = _cells(block[0])
        if not _is_separator(_cells(block[1])):
            continue
        rows: list[dict] = []
        for line in block[2:]:
            values = _cells(line)
            if len(values) < len(header):
                values.extend([""] * (len(header) - len(values)))
            rows.append(dict(zip(header, values[: len(header)])))
        tables.append(rows)
    return tables


def parse_quantity(value: Any) -> float | None:
    """Parse RMB-style quantities such as ``2.1129万亿`` into base units."""

    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace("\t", "")
    if text in _EMPTY:
        return None
    match = _QUANTITY.fullmatch(text)
    if not match:
        return None
    number = float(match.group(1).replace(",", ""))
    return number * _UNIT_FACTORS.get(match.group(2) or "", 1.0)


def parse_percent(value: Any) -> float | None:
    """Parse a percentage as a fraction of one."""

    if value is None:
        return None
    if isinstance(value, bool):
        return None
    text = str(value).strip().replace("\t", "")
    if text in _EMPTY:
        return None
    if text.endswith("%"):
        text = text[:-1].strip()
    try:
        return float(text.replace(",", "")) / 100.0
    except ValueError:
        return None
