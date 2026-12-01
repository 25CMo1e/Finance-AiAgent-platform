"""知识库问答结果导出：Markdown、Word、对比 CSV 与入库。

导出的 Word 是自包含报告：回答正文、程序计算的对比表、图表和已引用来源。
“入库”复用同一份 Word，写入当前回答所属知识库并立即更新索引。
"""

from __future__ import annotations

import csv
import io
import re
import tempfile
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

from . import export, kb, tools

CONTENT_TYPES = {
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "md": "text/markdown; charset=utf-8",
    "csv": "text/csv; charset=utf-8",
}
EXTENSIONS = {"docx": ".docx", "md": ".md", "csv": ".csv"}
SUPPORTED_FORMATS = set(EXTENSIONS)


def _plain(value: object) -> str:
    return str(value or "").strip()


def _cell(value: object) -> str:
    return _plain(value).replace("\\", "\\\\").replace("|", "\\|").replace("\n", " ")


def _periods(comparison: dict) -> list[str]:
    periods = [_plain(period) for period in comparison.get("periods") or []]
    return [period for period in periods if period]


def _change_headers(periods: list[str]) -> list[str]:
    headers: list[str] = []
    for before, after in zip(periods, periods[1:]):
        headers.extend([
            f"{before}→{after} 变化额",
            f"{before}→{after} 变化率",
        ])
    return headers


def _table_rows(comparison: dict, groups: list[dict]) -> list[list[str]]:
    periods = _periods(comparison)
    rows: list[list[str]] = []
    for group in groups:
        report_type = _plain(group.get("report_type"))
        basis = _plain(group.get("basis"))
        for row in group.get("rows") or []:
            values = row.get("values") or []
            changes = row.get("changes") or []
            values_by_period = {
                _plain(value.get("period")): _plain(value.get("display"))
                for value in values
            }
            if not values_by_period:
                values_by_period = {
                    periods[0] if periods else "": _plain(row.get("prior_display")),
                    periods[1] if len(periods) > 1 else "": _plain(row.get("current_display")),
                }
            changes_by_pair = {
                (_plain(change.get("from")), _plain(change.get("to"))): change
                for change in changes
            }
            cells = [
                report_type,
                _plain(row.get("metric")),
                basis,
                *[values_by_period.get(period, "—") for period in periods],
            ]
            for before, after in zip(periods, periods[1:]):
                change = changes_by_pair.get((before, after)) or {}
                cells.extend([
                    _plain(change.get("delta_display")) or "—",
                    _plain(change.get("pct_display")) or "—",
                ])
            cells.append(" ".join(f"[{number}]" for number in row.get("sources") or []))
            rows.append(cells)
    return rows


def _comparison_markdown(comparison: dict, groups: list[dict], *,
                         heading_level: int = 2) -> str:
    periods = _periods(comparison)
    if len(periods) < 2:
        return ""
    change_headers = _change_headers(periods)
    lines: list[str] = []
    for group in groups:
        report_type = _plain(group.get("report_type")) or "对比"
        basis = _plain(group.get("basis")) or "—"
        lines.extend([
            f"{'#' * heading_level} {report_type}",
            "",
            f"口径：{basis}",
            "",
            "| 指标 | " + " | ".join(periods) + " | "
            + " | ".join(change_headers) + " | 来源 |",
            "| --- | " + " | ".join("---:" for _ in periods) + " | "
            + " | ".join("---:" for _ in change_headers) + " | --- |",
        ])
        for row in group.get("rows") or []:
            values = {
                _plain(value.get("period")): _plain(value.get("display"))
                for value in row.get("values") or []
            }
            if not values:
                values = {
                    periods[0]: _plain(row.get("prior_display")),
                    periods[1]: _plain(row.get("current_display")),
                }
            changes = {
                (_plain(change.get("from")), _plain(change.get("to"))): change
                for change in row.get("changes") or []
            }
            cells = [_cell(row.get("metric"))]
            cells.extend(_cell(values.get(period, "—")) for period in periods)
            for before, after in zip(periods, periods[1:]):
                change = changes.get((before, after)) or {}
                cells.extend([
                    _cell(change.get("delta_display") or "—"),
                    _cell(change.get("pct_display") or "—"),
                ])
            cells.append(" ".join(f"[{number}]" for number in row.get("sources") or []))
            lines.append("| " + " | ".join(cells) + " |")
        note = _plain(group.get("note"))
        if note:
            lines.extend(["", f"> {note}"])
        lines.append("")
    return "\n".join(lines).rstrip()


def _used_citation_indexes(result: dict) -> set[int]:
    indexes = {
        int(number)
        for number in re.findall(r"\[(\d+)\]", _plain(result.get("answer")))
    }
    comparison = result.get("comparison") or {}
    for key in ("groups", "all_groups"):
        for group in comparison.get(key) or []:
            for row in group.get("rows") or []:
                indexes.update(
                    int(number) for number in row.get("sources") or []
                    if str(number).isdigit()
                )
    for citation in result.get("citations") or []:
        if citation.get("used") and str(citation.get("index")).isdigit():
            indexes.add(int(citation["index"]))
    return indexes


def _citations_markdown(result: dict) -> str:
    citations = {
        int(citation["index"]): citation
        for citation in result.get("citations") or []
        if str(citation.get("index")).isdigit()
    }
    used = _used_citation_indexes(result)
    if not used:
        return ""
    lines = ["## 引文来源", ""]
    for index in sorted(used):
        citation = citations.get(index)
        if not citation:
            continue
        source = _plain(citation.get("source")) or Path(
            str(citation.get("path") or "")).name
        section = _plain(citation.get("section"))
        project = _plain(citation.get("project"))
        label = f"[{index}] {source}"
        if section:
            label += f" · {section}"
        if project:
            label = f"{project} / {label}"
        lines.extend([f"**{label}**", "", _plain(citation.get("text")) or "（无原文）", ""])
    return "\n".join(lines).rstrip()


def build_markdown(result: dict, *, chart_refs: bool = False) -> str:
    question = _plain(result.get("question")) or "知识库问答报告"
    scope = _plain(result.get("scope")) or "全部知识库"
    retrieval = _plain(result.get("retrieval")) or "—"
    model = _plain((result.get("llm") or {}).get("model"))
    generated = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    meta = [f"生成时间：{generated}", f"知识库：{scope}", f"检索：{retrieval}"]
    if model:
        meta.append(f"模型：{model}")

    lines = [
        f"# {question}",
        "",
        "> 本报告由知识库问答生成，依据回答中标注的引用资料；"
        "金额、变化额和变化率由程序计算。",
        "> " + "｜".join(meta),
        "",
        "---",
        "",
        _plain(result.get("answer")) or "（本次回答没有正文）",
    ]

    comparison = result.get("comparison") or {}
    if comparison.get("available"):
        periods = _periods(comparison)
        lines.extend(["", "## 数据对比", ""])
        lines.append("以下表格覆盖问题中的全部期间，并按相邻期间逐段计算变化：")
        lines.append("")
        default_table = _comparison_markdown(
            comparison, comparison.get("groups") or [], heading_level=3)
        if default_table:
            lines.extend([default_table, ""])

        all_groups = comparison.get("all_groups") or []
        counts = comparison.get("counts") or {}
        if all_groups and int(counts.get("all") or 0) > int(counts.get("key") or 0):
            all_table = _comparison_markdown(
                comparison, all_groups, heading_level=4)
            if all_table:
                lines.extend(["### 全部可比科目", "", all_table, ""])

        notes = comparison.get("notes") or []
        if notes:
            lines.extend(["### 对比说明", "", *[f"- {_plain(note)}" for note in notes], ""])

        if chart_refs:
            charts = [
                chart for chart in comparison.get("charts") or []
                if _plain(chart.get("svg"))
            ]
            if charts:
                lines.extend(["## 图表", ""])
                for index, chart in enumerate(charts, start=1):
                    title = _plain(chart.get("title")) or f"对比图 {index}"
                    lines.extend([f"![{title}](chart-{index}.svg)", ""])
        elif periods:
            lines.append("（柱状图可在系统页面查看，或导出 Word 报告保留图表。）")
            lines.append("")

    citations = _citations_markdown(result)
    if citations:
        lines.extend(["", citations])
    return "\n".join(lines).rstrip() + "\n"


def build_csv(result: dict) -> bytes:
    comparison = result.get("comparison") or {}
    if not comparison.get("available"):
        raise ValueError("当前回答没有可导出的对比数据。")
    periods = _periods(comparison)
    if len(periods) < 2:
        raise ValueError("当前对比数据不足两期，无法导出 CSV。")
    groups = comparison.get("all_groups") or comparison.get("groups") or []
    header = ["报表", "指标", "口径", *periods, *_change_headers(periods), "来源"]
    out = io.StringIO(newline="")
    writer = csv.writer(out)
    writer.writerow(header)
    writer.writerows(_table_rows(comparison, groups))
    return out.getvalue().encode("utf-8-sig")


def _filename(result: dict, fmt: str, *, unique: bool = False) -> str:
    question = _plain(result.get("question")) or "知识库问答"
    stem = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", question)
    stem = re.sub(r"\s+", " ", stem).strip(" ._")[:48] or "知识库问答"
    stamp = time.strftime("%Y%m%d_%H%M%S")
    suffix = f"_{uuid.uuid4().hex[:6]}" if unique else ""
    return f"知识库问答_{stem}_{stamp}{suffix}{EXTENSIONS[fmt]}"


def export_answer(result: dict, fmt: str) -> dict:
    fmt = _plain(fmt).lower().lstrip(".")
    if fmt not in SUPPORTED_FORMATS:
        raise ValueError(f"不支持的导出格式：{fmt}")
    if fmt == "md":
        body = build_markdown(result).encode("utf-8")
    elif fmt == "csv":
        body = build_csv(result)
    else:
        with tempfile.TemporaryDirectory(prefix="kb-export-") as tmp:
            temp_dir = Path(tmp)
            for index, chart in enumerate(
                    (result.get("comparison") or {}).get("charts") or [], start=1):
                svg = _plain(chart.get("svg"))
                if svg:
                    (temp_dir / f"chart-{index}.svg").write_text(svg, encoding="utf-8")
            document = temp_dir / "report.docx"
            markdown = build_markdown(result, chart_refs=True)
            export.export(
                markdown, document, fmt="docx",
                title=_plain(result.get("question")) or "知识库问答报告",
                base_dir=temp_dir,
            )
            body = document.read_bytes()
    return {
        "body": body,
        "filename": _filename(result, fmt),
        "content_type": CONTENT_TYPES[fmt],
    }


def archive_answer(
    result: dict,
    category: str,
    *,
    kb_root: Path | str = kb.DEFAULT_KB_DIR,
    index_fn: Optional[Callable[[list[str], Path], dict]] = None,
) -> dict:
    exported = export_answer(result, "docx")
    project = kb.ensure_project(Path(kb_root), _plain(category) or kb.UNCATEGORIZED)
    materials = project / kb.MATERIALS_DIRNAME
    materials.mkdir(parents=True, exist_ok=True)
    target = materials / _filename(result, "docx", unique=True)
    target.write_bytes(exported["body"])

    if index_fn is None:
        outcome = tools.call(
            "kb_index", paths=[str(target)], kb_dir=str(project))
    else:
        outcome = index_fn([str(target)], project)
    return {
        "ok": bool(outcome.get("ok")),
        "path": str(target),
        "filename": target.name,
        "category": kb.project_name(project),
        "stats": outcome.get("result") if outcome.get("ok") else None,
        "error": outcome.get("error") or "",
    }
