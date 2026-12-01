"""知识库问答：本地检索（BM25 + 向量）→ 带引用的回答。

分层很薄，但三件事必须分清：

1. **检索**用 :func:`comps_agent.kb.search`（内部已做权限过滤与 RRF 融合）；
2. **生成**只允许用检索到的资料，且走 ``scope="internal"``，受数据边界开关约束；
3. **降级**要如实：模型不可用/被拦截时，直接把原文片段当答案返回，并说明原因，
   不编造答案、不假装是模型结论。

回答里统一带 ``citations``（编号、来源文件、章节、片段），便于人工复核。
"""

from __future__ import annotations

import html as html_lib
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Callable, Optional

from . import charts, documents, kb, llm, mdrender

DEFAULT_TOP_K = 5
CONTEXT_CHARS = 600          # 送进模型的单个片段长度
MAX_CONTEXT_CHUNKS = 8       # 即使 top_k 更大，也不无限膨胀上下文
MAX_AGGREGATE_CHUNKS = 100   # 精确枚举结果的上限，不按普通 Top-K 截断
MAX_CONTEXT_CHARS = 32000    # 跨期比较的上下文预算，按字符而非条数控制
MAX_TABLE_CONTEXT_CHUNKS = 500
MAX_FULL_TABLE_CONTEXT_CHARS = 50000

_PROFILE_SETTINGS = {
    "fact": {"top_k": 5, "context_chunks": 48, "context_chars": 12000},
    "compare": {"top_k": 10, "context_chunks": 220, "context_chars": MAX_CONTEXT_CHARS},
    "summary": {"top_k": 12, "context_chunks": 24, "context_chars": 16000},
}
_COMPARE_INTENT = re.compile(
    r"对比|比较|相比|变化|变动|增减|差异|区别|从.+到|较.+"
    r"(?:增长|下降|提高|减少)|vs\.?|versus", re.I)
_SUMMARY_INTENT = re.compile(
    r"总结|概括|归纳|分析|评价|评估|整体|综合|趋势|怎么看|如何看|研判|"
    r"能力|水平|表现|质量|效率")

_TABLE_META_FIELDS = {"项目", "目项", "行次", "序号", "附注", "备注"}
_MAX_DEFAULT_COMPARISON_ROWS = 24
_TABLE_PERIOD_RE = re.compile(r"报表日期=(\d{4}-\d{2}(?:-\d{2})?)")
_TABLE_TYPE_RE = re.compile(r"报表类型=([^ ]+)")
_TABLE_ROW_RE = re.compile(r"(?:^|\s)行=(\d+)\s+(.*)$", re.S)
_MISSING_DISPLAY = "缺失（非0）"


def classify_question(question: str) -> dict:
    """把问题分成单点事实、跨期比较、汇总分析，并给出检索预算。"""

    text = question or ""
    periods = kb.query_periods(text)
    report_types = kb.query_report_types(text)
    if len(periods) >= 2 or _COMPARE_INTENT.search(text):
        profile = "compare"
    elif _SUMMARY_INTENT.search(text):
        profile = "summary"
    else:
        profile = "fact"
    return {
        "profile": profile,
        "periods": periods,
        "report_types": report_types,
        **_PROFILE_SETTINGS[profile],
    }


def _normalize_metric(label: str) -> str:
    value = re.sub(r"\s+", "", label or "")
    value = re.sub(r"^[一二三四五六七八九十]+、", "", value)
    value = re.sub(r"^(?:减|加|其中)[:：]?", "", value)
    value = re.sub(r"[（(][^）)]*[）)]", "", value)
    value = value.replace("合计", "总计")
    value = value.replace("：", "").replace(":", "")
    return value.strip("_-— ")


def _decimal_value(value: str) -> Optional[Decimal]:
    text = (value or "").strip()
    if kb._is_dash_zero_cell(text):  # noqa: SLF001 - 与入库解析共用同一口径
        return Decimal(0)
    if kb._is_missing_cell(text):  # noqa: SLF001
        return None
    negative = text.startswith("(") and text.endswith(")")
    if negative:
        text = text[1:-1]
    text = (text.replace(",", "").replace("，", "")
            .replace("￥", "").replace("¥", "").replace("$", ""))
    text = re.sub(r"\s+", "", text)
    try:
        number = Decimal(text)
    except (InvalidOperation, ValueError):
        return None
    return -number if negative else number


def _field_base(key: str) -> str:
    return re.sub(r"_\d+$", "", key or "")


def _citation_table_rows(citations: list[dict]) -> list[dict]:
    """把表格引文还原成逻辑行；左右并排的两栏会拆成两条逻辑行。"""

    raw_rows: list[dict] = []
    for cite in citations:
        text = str(cite.get("text") or "")
        period_match = _TABLE_PERIOD_RE.search(text)
        type_match = _TABLE_TYPE_RE.search(text)
        row_match = _TABLE_ROW_RE.search(text)
        if not (period_match and type_match and row_match):
            continue
        period = period_match.group(1)
        report_type = type_match.group(1)
        pairs: list[tuple[str, str]] = []
        for chunk in row_match.group(2).split(" | "):
            if "=" not in chunk:
                continue
            key, value = chunk.split("=", 1)
            pairs.append((re.sub(r"\s+", "", key), value.strip()))
        starts = [
            index for index, (key, _value) in enumerate(pairs)
            if _field_base(key) in ("项目", "目项")
        ]
        if not starts:
            continue
        for position, start in enumerate(starts):
            end = starts[position + 1] if position + 1 < len(starts) else len(pairs)
            group = pairs[start:end]
            if not group:
                continue
            label = group[0][1].strip(" ：:")
            fields: dict[str, str] = {}
            for key, value in group[1:]:
                fields.setdefault(_field_base(key), value)
            row_number = next((
                re.sub(r"\D+", "", fields.get(key, ""))
                for key in ("行次", "序号")
                if re.sub(r"\D+", "", fields.get(key, ""))
            ), "")
            value_headers = [
                key for key, value in fields.items()
                if _field_base(key) not in _TABLE_META_FIELDS
                and str(value or "").strip()
            ]
            if not value_headers:
                continue
            raw_rows.append({
                "period": period,
                "report_type": report_type,
                "label": label,
                "row": row_number,
                "fields": fields,
                "headers": value_headers,
                "citation": cite.get("index"),
            })
    return raw_rows


def _requested_value_header(question: str, headers: list[str]) -> str:
    normalized = _normalize_metric(question)
    for token in ("累计", "本期", "当期", "期末", "期初"):
        if token not in normalized:
            continue
        matches = [key for key in headers if token in _normalize_metric(key)]
        if matches:
            return matches[0]
    return ""


def _citation_table_metrics(citations: list[dict], *, question: str = "") -> tuple[dict, dict]:
    """从完整表格行提取数值列，不依赖任何固定科目表。

    金额列由表头和数据本身选出：问题若点名某列表头则优先，否则取该表中最完整、
    且位置最靠前的数值列。跨期按表内「行次」对齐；没有行次时退回规范化标签。
    """

    raw_rows = _citation_table_rows(citations)
    header_counts: dict[tuple[str, str, str], int] = {}
    header_order: dict[tuple[str, str, str], int] = {}
    for row in raw_rows:
        for key in row["headers"]:
            identity = (row["period"], row["report_type"], key)
            header_counts[identity] = header_counts.get(identity, 0) + 1
            header_order.setdefault(identity, len(header_order))

    if not raw_rows:
        return {}, {}

    bases: dict[tuple[str, str], str] = {}
    for period, report_type in dict.fromkeys(
            (row["period"], row["report_type"]) for row in raw_rows):
        headers = [
            key for (item_period, item_type, key) in header_counts
            if item_period == period and item_type == report_type
        ]
        if not headers:
            continue
        requested_header = next(
            (key for key in headers if _normalize_metric(key) in _normalize_metric(question)),
            "",
        )
        if not requested_header:
            requested_header = _requested_value_header(question, headers)
        cumulative = [
            key for key in headers
            if "累计" in _normalize_metric(key)
        ]
        fallback_headers = (
            cumulative
            if report_type in ("利润表", "现金流量表") and cumulative
            else headers
        )
        bases[(period, report_type)] = requested_header or max(
            fallback_headers,
            key=lambda key: (
                header_counts[(period, report_type, key)],
                -header_order[(period, report_type, key)],
            ),
        )

    data: dict = {}
    basis_by_type: dict[str, list[str]] = {}
    for row in raw_rows:
        key = bases.get((row["period"], row["report_type"]))
        if not key or key not in row["fields"]:
            continue
        basis_by_type.setdefault(row["report_type"], [])
        if key not in basis_by_type[row["report_type"]]:
            basis_by_type[row["report_type"]].append(key)
        raw = row["fields"][key]
        number = _decimal_value(raw)
        metric = f"label:{_normalize_metric(row['label'])}"
        bucket = data.setdefault((row["period"], row["report_type"]), {})
        current = bucket.get(metric)
        if current is None or current.get("value") is None:
            bucket[metric] = {
                "value": number,
                "display": (
                    _MISSING_DISPLAY if number is None
                    else "0.00" if kb._is_dash_zero_cell(raw)  # noqa: SLF001
                    else raw
                ),
                "missing": number is None,
                "raw": raw,
                "citation": row["citation"],
                "label": row["label"],
                "row": row["row"],
                "field": key,
            }
    bases_rendered = {
        report_type: " / ".join(keys)
        for report_type, keys in basis_by_type.items()
    }
    return data, bases_rendered


def _period_matches(actual: str, requested: str) -> bool:
    if not actual or not requested:
        return False
    if (len(actual) >= 7 and len(requested) >= 7
            and actual[:7] == requested[:7]):
        return True
    return (
        actual == requested
        or actual.startswith(requested + "-")
        or requested.startswith(actual + "-")
    )


def _metrics_for_period(metrics: dict, period: str, report_type: str) -> dict:
    merged: dict = {}
    for (item_period, item_type), values in metrics.items():
        if item_type != report_type or not _period_matches(item_period, period):
            continue
        for metric, value in values.items():
            current = merged.get(metric)
            if (current is None
                    or (current.get("value") is None
                        and value.get("value") is not None)):
                merged[metric] = value
    return merged


def _requested_metric_names(question: str, metrics: dict) -> set[tuple[str, str]]:
    """问题里明确点到的科目优先放进默认对比表；只匹配实际标签，不做别名表。"""

    normalized_question = _normalize_metric(question)
    if not normalized_question:
        return set()
    requested: set[tuple[str, str]] = set()
    for (_period, report_type), values in metrics.items():
        for metric, observation in values.items():
            label = _normalize_metric(str(observation.get("label") or ""))
            if len(label) >= 2 and label in normalized_question:
                requested.add((report_type, metric))
    return requested


def _resolve_periods(requested: list[str], available: list[str]) -> list[str]:
    resolved: list[str] = []
    for item in requested:
        if re.fullmatch(r"\d{4}", item or ""):
            annual = [
                date for date in available if date.startswith(item + "-12")]
            matches = annual or [
                date for date in available if date.startswith(item + "-")]
            if matches:
                best = max(matches)
                if best not in resolved:
                    resolved.append(best)
            continue
        exact = [date for date in available if date == item]
        matches = exact or [
            date for date in available if _period_matches(date, item)]
        if not matches:
            continue
        best = sorted(matches, key=lambda date: (len(date), date))[0]
        if best not in resolved:
            resolved.append(best)
    return resolved


def _comparison_markdown(comparison: dict) -> str:
    if not comparison or not comparison.get("available"):
        return ""
    periods = comparison.get("periods") or []
    if len(periods) < 2:
        return ""
    change_headers: list[str] = []
    for before, after in zip(periods, periods[1:]):
        change_headers.extend([
            f"{before}→{after} 变化额",
            f"{before}→{after} 变化率",
        ])
    lines = [
        "| 报表 | 指标 | " + " | ".join(periods) + " | "
        + " | ".join(change_headers) + " | 口径 | 来源 |",
        "| --- | --- | " + " | ".join("---:" for _ in periods) + " | "
        + " | ".join("---:" for _ in change_headers) + " | --- | --- |",
    ]
    for group in comparison.get("groups") or []:
        for row in group.get("rows") or []:
            sources = " ".join(f"[{number}]" for number in row.get("sources") or [])
            values = row.get("values") or []
            changes = row.get("changes") or []
            lines.append(
                f"| {group['report_type']} | {row['metric']} | "
                + " | ".join(str(value.get("display") or "—") for value in values)
                + " | "
                + " | ".join(
                    f"{change.get('delta_display') or '—'} | "
                    f"{change.get('pct_display') or '—'}"
                    for change in changes
                )
                + " | "
                f"{group['basis']} | {sources} |"
            )
    notes = comparison.get("notes") or []
    if notes:
        lines.extend(["", *[f"- {note}" for note in notes]])
    coverage = comparison.get("coverage") or {}
    if coverage:
        rendered = "；".join(
            f"{period}: {'、'.join(report_types)}"
            for period, report_types in coverage.items()
        )
        lines.extend(["", f"覆盖情况：{rendered}"])
    return "\n".join(lines)


def build_fact(citations: list[dict], requested_periods: list[str], *,
               question: str = "") -> dict:
    """按问题点名的科目和期间生成确定性事实答复，保留原文的全部金额口径。"""

    rows = _citation_table_rows(citations)
    available = sorted({row["period"] for row in rows})
    periods = _resolve_periods(requested_periods, available)
    if not periods and len(available) == 1:
        periods = available
    result = {
        "available": False,
        "periods": periods,
        "rows": [],
        "markdown": "",
        "notes": [],
    }
    normalized_question = _normalize_metric(question)
    if not periods or not normalized_question:
        return result

    grouped: dict[tuple[str, str, str], dict] = {}
    for row in rows:
        label = _normalize_metric(row["label"])
        if len(label) < 2 or label not in normalized_question:
            continue
        if not any(_period_matches(row["period"], period) for period in periods):
            continue
        key = (row["period"], row["report_type"], label)
        item = grouped.setdefault(key, {
            "period": row["period"],
            "report_type": row["report_type"],
            "metric": row["label"],
            "values": [],
            "sources": set(),
        })
        existing = {name for name, _display in item["values"]}
        for header, raw in row["fields"].items():
            if _field_base(header) in _TABLE_META_FIELDS:
                continue
            display = (
                "0.00" if kb._is_dash_zero_cell(raw)  # noqa: SLF001
                else "" if kb._is_missing_cell(raw)  # noqa: SLF001
                else raw
            )
            if not display or header in existing:
                continue
            item["values"].append((header, display))
            existing.add(header)
        if isinstance(row.get("citation"), int):
            item["sources"].add(int(row["citation"]))

    groups = [item for item in grouped.values() if item["values"]]
    report_order = {"资产负债表": 0, "利润表": 1, "现金流量表": 2}
    groups.sort(key=lambda item: (
        periods.index(item["period"]) if item["period"] in periods else len(periods),
        report_order.get(item["report_type"], 9),
        item["metric"],
    ))
    result["rows"] = [
        {**item, "sources": sorted(item["sources"])}
        for item in groups
    ]
    if not result["rows"]:
        return result

    lines: list[str] = []
    current_period = current_type = ""
    for item in result["rows"]:
        if item["period"] != current_period or item["report_type"] != current_type:
            current_period, current_type = item["period"], item["report_type"]
            if lines:
                lines.append("")
            lines.append(f"### {current_period} · {current_type}")
        values = "；".join(f"{name} {display}" for name, display in item["values"])
        sources = " ".join(f"[{number}]" for number in item["sources"])
        lines.append(f"- **{item['metric']}**：{values}{(' ' + sources) if sources else ''}")
    lines.extend([
        "",
        "金额直接取自报表行；横线按 0 处理，空白按缺失处理。",
    ])
    result["available"] = True
    result["markdown"] = "\n".join(lines)
    result["notes"].append("单期事实由完整报表行直接提取，不参与 Top-K 片段排序。")
    return result


def _citation_context(citations: list[dict], indices: set[int]) -> str:
    blocks: list[str] = []
    for cite in citations:
        index = cite.get("index")
        if index not in indices:
            continue
        label = str(cite.get("source") or Path(cite.get("path", "")).name)
        if cite.get("section"):
            label += f"（{cite['section']}）"
        if cite.get("project"):
            label = f"{cite['project']} / {label}"
        blocks.append(f"[{index}] 来源：{label}\n{cite.get('text') or ''}")
    return "\n\n".join(blocks)


def _attach_citation_indexes(hits: list[dict], citations: list[dict]) -> list[dict]:
    """给整表命中补上最终引文编号；被预算截断的行保留数值但不挂引用。"""

    def identity(item: dict) -> tuple:
        return (
            item.get("chunk_id") or "",
            item.get("path") or "",
            (item.get("text") or "")[:100],
        )

    indexes = {identity(cite): cite.get("index") for cite in citations}
    return [dict(hit, index=indexes.get(identity(hit))) for hit in hits]


def _comparison_row(metric: str, observations: list[tuple[str, dict]], *,
                    is_key: bool, requested: bool) -> dict:
    """按期间顺序生成数值列和相邻期变化；所有金额均由程序计算。"""

    values = [
        {
            "period": period,
            "value": (float(observation["value"])
                      if observation.get("value") is not None else None),
            "display": observation["display"],
            "missing": bool(observation.get("missing")),
            "raw": observation.get("raw", observation["display"]),
            "source": observation.get("citation"),
        }
        for period, observation in observations
    ]
    changes: list[dict] = []
    for before, after in zip(values, values[1:]):
        if before["value"] is None or after["value"] is None:
            changes.append({
                "from": before["period"],
                "to": after["period"],
                "delta_value": None,
                "delta_display": "—（缺失，不计算）",
                "pct_display": "—",
                "missing": True,
            })
            continue
        delta = after["value"] - before["value"]
        pct = (delta / abs(before["value"]) * 100) if before["value"] else None
        changes.append({
            "from": before["period"],
            "to": after["period"],
            "delta_value": float(delta),
            "delta_display": f"{delta:+,.2f}",
            "pct_display": f"{pct:+.2f}%" if pct is not None else "—",
            "missing": False,
        })
    sources = sorted({
        int(value["source"])
        for value in values if isinstance(value.get("source"), int)
    })
    first, last = values[0], values[-1]
    has_missing = any(value["value"] is None for value in values)
    total_delta = None if has_missing else last["value"] - first["value"]
    total_pct = (
        None if total_delta is None or not first["value"]
        else total_delta / abs(first["value"]) * 100)
    return {
        "metric": metric,
        "values": values,
        "changes": changes,
        # 兼容两期调用方：prior/current 表示首末两期，delta/pct 表示首末两期变化。
        "prior_value": first["value"],
        "current_value": last["value"],
        "prior_display": first["display"],
        "current_display": last["display"],
        "delta_display": ("—（缺失，不计算）" if total_delta is None
                          else f"{total_delta:+,.2f}"),
        "pct_display": f"{total_pct:+.2f}%" if total_pct is not None else "—",
        "missing": has_missing,
        "sources": sources,
        "key": is_key,
        "requested": requested,
    }


def _comparison_importance(observations: list[tuple[str, dict]]) -> tuple[float, float]:
    """默认展示顺序只依据数据：优先变化额，其次当前量级。"""

    values = [
        float(observation["value"])
        for _period, observation in observations
        if observation.get("value") is not None
    ]
    delta = abs(values[-1] - values[0]) if len(values) >= 2 else 0.0
    scale = max((abs(value) for value in values), default=0.0)
    return delta, scale


def build_comparison(citations: list[dict], requested_periods: list[str], *,
                     question: str = "",
                     requested_metrics: Optional[set] = None) -> dict:
    """生成两套对比结果：默认高变化科目，以及全部期间可对齐科目。

    不维护固定科目白名单。默认表由问题点名科目和实际变化量选出；全科目表用于前端展开，
    不进入模型上下文，避免上下文膨胀和模型重新计算。
    """

    metrics, bases = _citation_table_metrics(citations, question=question)
    available = sorted({period for period, _report_type in metrics})
    periods = _resolve_periods(requested_periods, available)
    result = {
        "available": False,
        "periods": periods,
        "groups": [],
        "all_groups": [],
        "counts": {"key": 0, "all": 0},
        "charts": [],
        "coverage": {},
        "notes": [],
        "requested_metrics": [],
    }
    if len(periods) < 2:
        result["notes"].append("未同时找到两个期间的完整表格数据，未生成对比表。")
        return result

    if requested_metrics is None:
        requested = _requested_metric_names(question, metrics) if question else set()
    else:
        requested = {
            (report_type, str(metric))
            for report_type in {report_type for _period, report_type in metrics}
            for metric in requested_metrics
        }
    requested_labels: dict[str, str] = {}
    for (_period, report_type), values in metrics.items():
        for metric, observation in values.items():
            if (report_type, metric) not in requested:
                continue
            label = str(observation.get("label") or metric)
            key = _normalize_metric(label) or str(metric)
            current = requested_labels.get(key)
            # 同一科目在不同报表里可能只差空格/引号排版；只展示一个代表标签，
            # 优先选择空白更少的写法，避免对比结论出现重复科目。
            if current is None or len(label) < len(current):
                requested_labels[key] = label
    result["requested_metrics"] = sorted(requested_labels.values())

    key_count = all_count = 0
    report_types = list(dict.fromkeys(
        report_type for _period, report_type in metrics))
    for report_type in report_types:
        period_metrics = [
            (period, _metrics_for_period(metrics, period, report_type))
            for period in periods
        ]
        ordered: list[str] = []
        for _period, period_values in period_metrics:
            ordered.extend(
                metric for metric in period_values if metric not in ordered)
        common = [
            metric for metric in ordered
            if all(metric in period_values for _period, period_values in period_metrics)
        ]

        requested_names = [
            metric for metric in common if (report_type, metric) in requested]
        remaining = [
            metric for metric in common if (report_type, metric) not in requested]
        if requested:
            selected = requested_names
        else:
            remaining.sort(key=lambda metric: _comparison_importance([
                    (period, period_values[metric])
                    for period, period_values in period_metrics
                ]), reverse=True)
            selected = remaining[:_MAX_DEFAULT_COMPARISON_ROWS]
        selected_set = set(selected)
        key_rows = [
            _comparison_row(
                str(next(
                    (period_values[metric].get("label") or metric
                     for _period, period_values in period_metrics
                     if metric in period_values),
                    metric,
                )),
                [(period, period_values[metric])
                 for period, period_values in period_metrics],
                is_key=True, requested=(report_type, metric) in requested,
            )
            for metric in common if metric in selected_set
        ]

        full_rows = [
            _comparison_row(
                str(next(
                    (period_values[metric].get("label") or metric
                     for _period, period_values in period_metrics
                     if metric in period_values),
                    metric,
                )),
                [(period, period_values[metric])
                 for period, period_values in period_metrics],
                is_key=metric in selected_set,
                requested=(report_type, metric) in requested,
            )
            for metric in common
        ]
        if not full_rows:
            continue
        basis = bases.get(report_type, "")
        comparable = True
        note = (f"{'、'.join(periods)} 的{basis or report_type}可能为期间累计口径；"
                if "累计" in basis else "")
        if note:
            note += (
                    "6 月报表覆盖当年前 6 个月，12 月报表覆盖全年。"
                    "相邻期长度不同，变化额与变化率不能直接当作同口径同比。")
        if key_rows:
            result["groups"].append({
                "report_type": report_type,
                "basis": basis,
                "comparable": comparable,
                "rows": key_rows,
                "note": note,
            })
            key_count += len(key_rows)
        result["all_groups"].append({
            "report_type": report_type,
            "basis": basis,
            "comparable": comparable,
            "rows": full_rows,
            "note": note,
        })
        all_count += len(full_rows)

    result["available"] = bool(all_count)
    result["counts"] = {"key": key_count, "all": all_count}
    if not all_count:
        result["notes"].append("两个期间均有数据，但没有可对齐的数值科目。")
        return result

    result["notes"].append(
        "对比金额由完整报表行程序计算；变化率 =（后一期 - 前一期）/ |前一期|，"
        "按相邻期间逐段计算。")
    result["notes"].append(
        "金额栏中的横线（-、—、–）是零值写法，按0处理；空白、/、N/A、"
        "不适用等才是缺失值，不参与求和、变化率和图表。")
    if len(periods) > 2:
        result["notes"].append(
            "已按问题中的全部期间列示；不把跨期长度不同的累计数合并成一个总变化。")
    result["notes"].append(
        "默认仅展示问题点名科目；完整可比科目可在下方展开。"
        if result["requested_metrics"] else
        "默认展示变化额较大的科目；完整可比科目可在下方展开。")
    result["coverage"] = {
        period: sorted(
            {report_type for item_period, report_type in metrics
             if _period_matches(item_period, period)},
            key=lambda name: report_types.index(name),
        )
        for period in periods
    }
    for group in result["groups"]:
        chart_rows = [
            row for row in group["rows"]
            if all(value["value"] is not None and value["value"] > 0
                   for value in row["values"])
        ]
        chart_rows.sort(
            key=lambda row: abs(row["values"][-1]["value"]), reverse=True)
        chart_rows = chart_rows[:8]
        if chart_rows:
            title = f"{group['report_type']}主要科目（万元）"
            svg = charts.generic_bar_svg(
                [row["metric"] for row in chart_rows],
                [
                    (period, [
                        row["values"][index]["value"] / 10000
                        for row in chart_rows
                    ])
                    for index, period in enumerate(periods)
                ],
                title=title,
            )
            result["charts"].append({
                "title": title,
                "svg": svg,
            })
    result["markdown"] = _comparison_markdown(result)
    return result


def render_answer_html(answer: str, citations: list[dict]) -> str:
    """把 Markdown 回答渲染为安全 HTML，并把 [n] 换成可跳转的引用。"""

    if not (answer or "").strip():
        return ""
    known = {int(cite["index"]): cite for cite in citations
             if str(cite.get("index", "")).isdigit()}

    def mark(match: re.Match) -> str:
        number = int(match.group(1))
        if number not in known:
            return match.group(0)
        return f"\ue000{number}\ue001"

    prepared = re.sub(r"\[(\d+)\]", mark, answer)
    rendered = mdrender.render(prepared)
    for number, cite in known.items():
        label = str(cite.get("source") or "")
        if cite.get("section"):
            label += f" · {cite['section']}"
        if cite.get("project"):
            label = f"{cite['project']} / {label}"
        title = html_lib.escape(label, quote=True)
        rendered = rendered.replace(
            f"\ue000{number}\ue001",
            f'<span class="cite" data-cite-n="{number}" title="{title}">[{number}]</span>',
        )
    return rendered


def _snippet(hit: dict, limit: int = 240) -> str:
    text = (hit.get("text") or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit] + "…"


def build_context(hits: list[dict],
                  max_chunks: int = MAX_CONTEXT_CHUNKS,
                  max_chars: Optional[int] = None) -> tuple[str, list[dict]]:
    """把命中片段编号成 [1][2]…，返回 (给模型的上下文, 引用列表)。"""

    blocks: list[str] = []
    citations: list[dict] = []
    used_chars = 0
    for hit in hits[:max_chunks]:
        text = (hit.get("text") or "").strip()
        index = len(citations) + 1
        source = hit.get("source") or Path(hit.get("path", "")).name
        section = hit.get("section") or ""
        project = hit.get("project") or ""
        label = f"{source}（{section}）" if section else source
        if project:
            label = f"{project} / {label}"
        prefix = f"[{index}] 来源：{label}\n"
        separator = 2 if blocks else 0
        if max_chars is not None:
            remaining = max_chars - used_chars
            if remaining <= 0:
                break
            room = remaining - len(prefix) - separator
            if room <= 0 or (len(text) > room and citations):
                break
            if len(text) > room:
                text = text[:room]
        used_chars += len(prefix) + len(text) + separator
        blocks.append(prefix + text)
        citations.append({
            "index": index,
            "source": source,
            "section": section,
            "project": project,
            "kind": hit.get("kind", ""),
            "path": hit.get("path", ""),
            "chunk_id": hit.get("chunk_id", ""),
            "text": text,
            "snippet": _snippet(hit),
            "score": hit.get("score"),
            "bm25_rank": hit.get("bm25_rank"),
            "vector_rank": hit.get("vector_rank"),
            "period": hit.get("period", ""),
            "table_scan": bool(hit.get("table_scan")),
        })
    return "\n\n".join(blocks), citations


def _merge_hits(*groups: list[dict]) -> list[dict]:
    """按优先级合并多路召回，按 chunk/原文去重。"""

    out: list[dict] = []
    seen: set[tuple] = set()
    for group in groups:
        for hit in group:
            identity = (
                hit.get("chunk_id") or "",
                hit.get("path") or "",
                (hit.get("text") or "")[:100],
            )
            if identity in seen:
                continue
            seen.add(identity)
            out.append(hit)
    return out


def _aggregate_answer(aggregate: dict, citations: list[dict]) -> str:
    """结构化枚举题直接根据精确结果计数和列项，不让模型自行统计。"""

    field = str(aggregate.get("field") or "")
    year = str(aggregate.get("year") or "")
    value = str(aggregate.get("value") or "")
    total = int(aggregate.get("count") or 0)
    if aggregate.get("op") == "eq" and field == "行业":
        scope = f"{value}行业的项目"
    elif aggregate.get("op") == "eq":
        scope = f"{field}为{value}的项目"
    elif aggregate.get("op") == "year" and field == "投资时间":
        scope = f"{year}年投资项目"
    elif aggregate.get("op") == "year" and field == "退出时间":
        scope = f"{year}年退出项目"
    else:
        scope = f"{field}满足条件的项目"
    fields = list(aggregate.get("fields") or ["项目名称", field])
    lines = [f"知识库精确筛选到共 {total} 个{scope}。"]
    for cite in citations:
        text = cite.get("text") or ""
        name = kb._field_value(text, "项目名称", cite.get("source") or "")  # noqa: SLF001
        pieces = [f"项目名称：{name}"]
        for wanted in fields:
            if wanted == "项目名称":
                continue
            value = kb._field_value(text, wanted)  # noqa: SLF001
            if value:
                pieces.append(f"{wanted}：{value}")
        lines.append(f"[{cite['index']}] " + "；".join(pieces))
    if total > len(citations):
        lines.append(f"（结果较多，以上列出前 {len(citations)} 条）")
    return "\n".join(lines)


def _fallback_answer(citations: list[dict], reason: str, limit: int = 5) -> str:
    """模型不可用时的兜底：只列原文，不生成结论。"""

    if not citations:
        return "知识库中没有找到相关内容。可以换一种说法，或先把相关文件上传到知识库。"
    shown = citations[:max(1, limit)]
    lines = [
        f"模型侧没有生成结论：{reason}。以下是知识库中与问题最接近的原文片段，请人工判读：",
        "",
    ]
    for cite in shown:
        label = f"{cite['source']}（{cite['section']}）" if cite["section"] else cite["source"]
        if cite.get("project"):
            label = f"{cite['project']} / {label}"
        lines.append(f"[{cite['index']}] {label}")
        lines.append(cite["snippet"])
        lines.append("")
    if len(citations) > len(shown):
        lines.append(
            f"（仅列前 {len(shown)} 条；完整 {len(citations)} 条召回见下方「引文来源」）"
        )
    return "\n".join(lines).strip()


def ask(question: str, kb_dir: Path = kb.DEFAULT_KB_DIR, *, scope: str = "",
        top_k: Optional[int] = None, retrieval: Optional[str] = None,
        use_llm: bool = True,
        on_delta: Optional[Callable[[str], None]] = None,
        on_stage: Optional[Callable[[str, dict], None]] = None) -> dict:
    """检索 + 生成。``scope`` 为空 = 全局搜索（所有分类知识库）。"""

    question = (question or "").strip()
    if not question:
        return {"question": "", "answer": "请输入问题。", "answer_source": "none",
                "citations": [], "hits": 0, "retrieval": "none", "warnings": ["问题为空"],
                "vector": {}, "llm": {"used": False, "error": "问题为空"}}

    plan = classify_question(question)
    if top_k is None:
        effective_top_k = int(plan["top_k"])
    elif plan["profile"] == "fact":
        effective_top_k = max(1, int(top_k))
    else:
        effective_top_k = max(1, int(top_k), int(plan["top_k"]))
    plan["top_k"] = effective_top_k

    result = kb.search_scope(question, kb_root=Path(kb_dir), scope=scope or "",
                             top_k=effective_top_k,
                             retrieval=retrieval, snippet_chars=CONTEXT_CHARS)
    hits = result.get("hits") or []
    aggregate = result.get("aggregate")
    warnings = list(result.get("warnings") or [])
    table_scan_info = None
    table_scan_hits: list[dict] = []

    # 报表数据不能依赖 Top-K 是否碰巧召回。扫描范围只由结构化条件决定：
    # 显式点名的报表类型、问题中的期间，以及比较/分析类问题。不从科目词反推报表。
    table_scan_needed = bool(
        plan["report_types"]
        or plan["periods"]
        or plan["profile"] in ("compare", "summary")
    )
    if not aggregate and table_scan_needed:
        table_scan = kb.period_table_hits(
            question, kb_root=Path(kb_dir), scope=scope or "",
            scan_all=plan["profile"] in ("compare", "summary"))
        table_scan_hits = list(table_scan.get("hits") or [])
        if plan["profile"] == "fact" and table_scan_hits:
            # 事实题已有明确期间时，以按期间筛过的整表行为准，避免同科目的其它期间混入。
            hits = table_scan_hits
        else:
            hits = _merge_hits(table_scan_hits, hits)
        if not table_scan.get("hits") and plan["profile"] == "compare":
            # 非表格型比较：按期间拆成子查询，避免原问题里的两个期间互相稀释。
            base = kb.strip_periods(question)
            for period in plan["periods"]:
                subquery = f"{period} {base}".strip()
                if not subquery or subquery == period:
                    continue
                sub = kb.search_scope(
                    subquery, kb_root=Path(kb_dir), scope=scope or "",
                    top_k=max(4, effective_top_k), retrieval=retrieval,
                    snippet_chars=CONTEXT_CHARS)
                hits = _merge_hits(hits, sub.get("hits") or [])
                warnings.extend(sub.get("warnings") or [])
        warnings.extend(table_scan.get("warnings") or [])
        table_scan_info = {
            "periods": table_scan.get("periods") or [],
            "report_types": table_scan.get("report_types") or [],
            "coverage": table_scan.get("coverage") or {},
            "rows": len(table_scan.get("hits") or []),
            "truncated": bool(table_scan.get("truncated")),
            "scan_all": bool(table_scan.get("scan_all")),
        }
        result = dict(result)
        result["hits"] = hits

    context_limit = (min(len(hits), MAX_AGGREGATE_CHUNKS)
                     if aggregate else int(plan["context_chunks"]))
    context_chars = int(plan["context_chars"])
    if table_scan_hits:
        context_limit = min(len(hits), max(context_limit, MAX_TABLE_CONTEXT_CHUNKS))
        context_chars = max(context_chars, MAX_FULL_TABLE_CONTEXT_CHARS)
    context, citations = build_context(
        hits, max_chunks=context_limit,
        max_chars=None if aggregate else context_chars)
    comparison = None
    fact = None
    calculated = ""
    llm_context = context
    if plan["profile"] in ("compare", "summary") and table_scan_info:
        comparison_rows = (
            _attach_citation_indexes(table_scan_hits, citations)
            if table_scan_hits else citations
        )
        comparison_periods = (
            plan["periods"] or table_scan_info.get("periods") or [])
        comparison = build_comparison(
            comparison_rows, comparison_periods, question=question)
        if comparison.get("available"):
            calculated = comparison.get("markdown", "")
            source_indices = {
                number
                for group in comparison.get("groups") or []
                for row in group.get("rows") or []
                for number in row.get("sources") or []
            }
            if source_indices:
                llm_context = _citation_context(citations, source_indices)
    if plan["profile"] == "fact" and table_scan_hits:
        fact_rows = _attach_citation_indexes(table_scan_hits, citations)
        fact = build_fact(
            fact_rows,
            plan["periods"] or table_scan_info.get("periods") or [],
            question=question,
        )
        if fact.get("available"):
            calculated = fact.get("markdown", "")
            source_indices = {
                number
                for row in fact.get("rows") or []
                for number in row.get("sources") or []
            }
            if source_indices:
                llm_context = _citation_context(citations, source_indices)

    answer = ""
    answer_source = "none"
    llm_info: dict = {"used": False, "model": "", "error": ""}
    quality = documents.text_quality("\n".join(hit.get("text", "") for hit in hits)) if hits else None
    if aggregate and not hits:
        answer = _aggregate_answer(aggregate, citations)
        answer_source = "exact"
    elif fact and fact.get("available"):
        answer = fact["markdown"]
        answer_source = "exact"
    elif comparison and comparison.get("available") and not use_llm:
        labels = "、".join(comparison.get("requested_metrics") or [])
        answer = (
            "已从完整报表行生成"
            + (f"「{labels}」的" if labels else "")
            + "确定性跨期对比；金额、变化额和变化率见下方数据对比表。"
        )
        answer_source = "exact"
    elif not hits:
        answer = ("知识库中没有检索到相关内容。可能原因：文件还没入库、问题里的说法与资料差别较大，"
                  "或所选分类里没有相关资料（可以切到「全局搜索」再试一次）。")
        answer_source = "none"
    elif quality and not quality["readable"]:
        # 命中的是乱码（典型原因：PDF 子集字体/CID 编码没解出来、扫描件、编码不对）。
        # 交给模型只会得到"无法辨识"，所以这里直接给出可操作结论，且不把乱码发出去。
        answer = (
            f"命中的片段文本无法正常识别（{quality['reason']}），不是有效原文，因此没有生成结论。\n"
            "这类文本通常来自：扫描件/图片型 PDF、使用子集字体或 CID 编码的 PDF、文件编码不对。\n"
            "建议：①重新上传文字版或已 OCR 的文件；②如果是 PDF，确认服务端已装解析库 "
            "（.venv/bin/python -m pip install pypdf）后重新入库；③也可以换关键词再试，"
            "确认问题是否确实存在于资料里。"
        )
        answer_source = "unreadable"
        warnings.append(f"命中片段可读性过低（{quality['reason']}），已跳过模型生成")
    elif aggregate:
        answer = _aggregate_answer(aggregate, citations)
        answer_source = "exact"
    elif not use_llm:
        answer = _fallback_answer(citations, "已按设置关闭模型生成")
        answer_source = "excerpts"
    else:
        try:
            llm_info["model"] = llm.kb_model_name()
            if on_stage is not None:
                on_stage("generating", {
                    "model": llm_info["model"],
                    "hits": len(hits),
                    "context_chars": len(llm_context),
                    "comparison": bool(comparison and comparison.get("available")),
                })
            stream_meta: dict = {}
            if on_delta is not None:
                parts: list[str] = []
                for piece in llm.answer_from_context_stream(
                        question, llm_context, calculated=calculated,
                        meta=stream_meta):
                    parts.append(piece)
                    on_delta(piece)
                answer = "".join(parts)
                if stream_meta.get("finish_reason") == "length":
                    warnings.append("模型输出达到长度上限，回答可能未完整结束")
            else:
                answer = llm.answer_from_context(
                    question, llm_context, calculated=calculated)
            if answer.strip():
                answer_source = "llm"
                llm_info["used"] = True
            else:
                reason = "未配置模型 API Key" if not llm.available() else "模型未返回内容"
                answer = _fallback_answer(citations, reason)
                answer_source = "excerpts"
        except Exception as exc:  # noqa: BLE001 - 边界拦截/网络失败都要降级而不是报错
            llm_info["error"] = f"{type(exc).__name__}: {exc}"
            blocked = "数据边界" in str(exc)
            empty = isinstance(exc, llm.ModelEmptyResponse)
            answer = _fallback_answer(
                citations,
                "模型调用被数据边界策略拦截" if blocked
                else ("模型未返回正文" if empty else "模型调用失败"))
            answer_source = "excerpts"
            warnings.append(llm_info["error"][:200])

    # 标注"哪几条引用真的被回答用到"：引用清单是**召回结果**，不等于答案依据。
    # 模型按提示词要求用 [n] 标注依据，所以从答案里反解；只给原文片段时全部算用到。
    used: set[int] = set()
    if answer_source == "llm":
        used = {int(n) for n in re.findall(r"\[(\d+)\]", answer) if n.isdigit()}
    elif answer_source == "exact" and fact and fact.get("available"):
        used = {
            int(number)
            for row in fact.get("rows") or []
            for number in row.get("sources") or []
        }
    elif answer_source == "exact" and comparison and comparison.get("available"):
        used = {
            int(number)
            for group in comparison.get("groups") or []
            for row in group.get("rows") or []
            for number in row.get("sources") or []
        }
    elif answer_source in ("excerpts", "exact"):
        used = {cite["index"] for cite in citations}
    for cite in citations:
        cite["used"] = cite["index"] in used
    answer_html = (
        render_answer_html(answer, citations)
        if answer_source in ("llm", "exact") else ""
    )

    return {
        "question": question,
        "answer": answer,
        "answer_html": answer_html,
        "answer_source": answer_source,     # llm / excerpts / none
        "query_mode": result.get("query_mode", "rag"),
        "aggregate": aggregate,
        "citations": citations,
        "used_count": sum(1 for cite in citations if cite["used"]),
        "hits": len(hits),
        "retrieval_plan": {
            **plan,
            "effective_top_k": effective_top_k,
            "context_chars": len(context),
            "llm_context_chars": len(llm_context),
            "table_scan": table_scan_info,
        },
        "retrieval": result.get("retrieval", ""),
        "bm25_mode": result.get("mode", ""),
        "vector": result.get("vector") or {},
        "quality": quality,
        "warnings": warnings,
        "llm": llm_info,
        "comparison": comparison,
        "fact": fact,
        "kb_dir": str(kb_dir),
        "scope": result.get("scope", ""),
        "projects": result.get("projects", 0),
    }
