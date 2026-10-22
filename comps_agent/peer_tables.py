"""Deterministic peer-comparison tables and fixed architecture narrative."""

from __future__ import annotations

from typing import Any


def _x(value):
    return "n/a" if value is None else f"{float(value):.1f}x"


def _pct(value):
    return "n/a" if value is None else f"{float(value):.1f}%"


def _money(value):
    return "n/a" if value is None else f"{float(value):.2f}"


def _cell(value) -> str:
    text = "n/a" if value is None else str(value)
    return text.replace("|", "\\|").replace("\n", " ")


def _table(headers: list[str], rows: list[list[Any]]) -> str:
    lines = [
        "| " + " | ".join(headers) + " |",
        "|" + "|".join("---" for _ in headers) + "|",
    ]
    lines.extend(
        "| " + " | ".join(_cell(value) for value in row) + " |"
        for row in rows
    )
    return "\n".join(lines)


def _company_map(calculated: dict) -> dict[str, dict]:
    return {
        str(item.get("ticker") or item.get("name") or ""): item
        for item in calculated.get("companies") or []
        if isinstance(item, dict)
    }


def build_peer_tables(calculated: dict) -> dict:
    metrics = calculated.get("metrics") or {}
    rows = metrics.get("rows") or []
    companies = _company_map(calculated)
    missing_fx = list(calculated.get("missing_fx") or [])

    scope_rows = []
    for index, row in enumerate(rows):
        company = companies.get(str(row.get("ticker") or ""), {})
        role = "目标公司" if index == 0 else "可比公司"
        reason = str(company.get("notes") or "").strip()
        if not reason:
            reason = "同行业、业务模式或交易结构可比"
        scope_rows.append(
            {
                "ticker": row.get("ticker"),
                "name": row.get("name"),
                "role": role,
                "industry": row.get("industry") or company.get("industry") or "",
                "reason": reason,
            }
        )

    valuation_rows = []
    operating_rows = []
    quality_rows = []
    for row in rows:
        valuation_rows.append(
            {
                "ticker": row.get("ticker"),
                "name": row.get("name"),
                "market_cap": row.get("market_cap"),
                "ev": row.get("ev"),
                "ltm_revenue": row.get("ltm_revenue"),
                "ev_revenue": row.get("ev_revenue"),
                "ev_gross_profit": row.get("ev_gross_profit"),
                "pe": row.get("pe"),
                "pb": row.get("pb"),
                "ev_multiple_applicable": row.get("ev_multiple_applicable", True),
            }
        )
        operating_rows.append(
            {
                "ticker": row.get("ticker"),
                "name": row.get("name"),
                "ltm_revenue": row.get("ltm_revenue"),
                "revenue_growth": row.get("growth"),
                "gross_margin": row.get("gross_margin"),
                "op_margin": row.get("op_margin"),
                "rule_of_40": row.get("rule_of_40"),
            }
        )
        warnings = []
        for key, label in (
            ("market_cap", "市值"),
            ("ev", "EV"),
            ("ltm_revenue", "LTM 营收"),
            ("gross_margin", "毛利率"),
            ("growth", "增速"),
            ("op_margin", "营业利润率"),
        ):
            if row.get(key) is None:
                warnings.append(f"{label}缺失")
        for key, label in (("pe", "PE"), ("pb", "PB")):
            value = row.get(key)
            if value is None:
                warnings.append(f"{label}缺失")
            elif isinstance(value, (int, float)) and value < 0:
                warnings.append(f"{label}为负，估值口径需复核")
        if not row.get("ev_multiple_applicable", True):
            warnings.append("金融业，EV 倍数不参与统计")
        quality_rows.append(
            {
                "ticker": row.get("ticker"),
                "name": row.get("name"),
                "warnings": warnings,
            }
        )

    scope_md = _table(
        ["公司", "代码", "角色", "行业", "纳入理由"],
        [[r["name"], r["ticker"], r["role"], r["industry"], r["reason"]] for r in scope_rows],
    )
    valuation_md = _table(
        ["公司", "市值", "EV", "LTM 营收", "EV/Revenue", "EV/Gross Profit", "PE", "PB"],
        [
            [
                r["name"],
                _money(r["market_cap"]),
                _money(r["ev"]),
                _money(r["ltm_revenue"]),
                _x(r["ev_revenue"]),
                _x(r["ev_gross_profit"]),
                "n.a." if r["pe"] is None else f"{r['pe']:.2f}",
                "n.a." if r["pb"] is None else f"{r['pb']:.2f}",
            ]
            for r in valuation_rows
        ],
    )
    operating_md = _table(
        ["公司", "LTM 营收", "营收增速", "毛利率", "营业利润率", "Rule of 40"],
        [
            [
                r["name"],
                _money(r["ltm_revenue"]),
                _pct(r["revenue_growth"]),
                _pct(r["gross_margin"]),
                _pct(r["op_margin"]),
                _money(r["rule_of_40"]),
            ]
            for r in operating_rows
        ],
    )
    quality_md = _table(
        ["公司", "数据警告"],
        [
            [r["name"], "；".join(r["warnings"]) or "无明显警告"]
            for r in quality_rows
        ],
    )
    missing = [
        f"{r['name']}：{item}"
        for r in quality_rows
        for item in r["warnings"]
    ]
    if missing_fx:
        missing.append("缺少汇率：" + "、".join(missing_fx))
    return {
        "scope_table": scope_md,
        "valuation_table": valuation_md,
        "operating_table": operating_md,
        "data_quality_table": quality_md,
        "tables": {
            "scope": scope_rows,
            "valuation": valuation_rows,
            "operating": operating_rows,
            "data_quality": quality_rows,
        },
        "missing": missing,
        "markdown": "\n\n".join(
            [
                "## 可比组与纳入理由\n\n" + scope_md,
                "## 估值倍数\n\n" + valuation_md,
                "## 增长与盈利能力\n\n" + operating_md,
                "## 数据质量\n\n" + quality_md,
            ]
        ),
    }


def _best(rows: list[dict], key: str, reverse: bool = True) -> dict | None:
    pool = [row for row in rows if isinstance(row.get(key), (int, float))]
    return sorted(pool, key=lambda row: row[key], reverse=reverse)[0] if pool else None


def build_peer_structure(calculated: dict, tables: dict) -> dict:
    metrics = calculated.get("metrics") or {}
    rows = metrics.get("rows") or []
    if not rows:
        raise ValueError("peer analysis has no companies")
    target = rows[0]
    companies = _company_map(calculated)
    industries = sorted({str(row.get("industry") or "") for row in rows if row.get("industry")})
    core_median = metrics.get("core_median") or {}
    growth_best = _best(rows, "growth")
    margin_best = _best(rows, "op_margin")
    quality_names = [
        item["name"]
        for item in tables["tables"]["data_quality"]
        if item.get("warnings")
    ]
    target_notes = companies.get(str(target.get("ticker") or ""), {}).get("notes") or ""
    sections = {
        "value_chain": (
            f"可比组涉及行业为{'、'.join(industries) or '未分类'}。"
            f"目标公司主营信息：{target_notes or 'MCP 未返回主营业务说明'}。"
            "行业结构分析只依据 MCP 返回的业务分类，不对未披露的价值链环节作推断。"
        ),
        "peer_scope": (
            f"本次共纳入 {len(rows)} 家公司，目标公司为 {target.get('name')}。"
            "具体纳入理由、角色与行业标签见表格。"
        ),
        "valuation_framework": (
            "估值以 EV/Revenue 和 EV/Gross Profit 为主，PE/PB 作为补充。"
            f"核心组中位数：EV/Revenue {_x(core_median.get('ev_revenue'))}，"
            f"EV/Gross Profit {_x(core_median.get('ev_gross_profit'))}。"
        ),
        "growth_quality": (
            f"营收增速最高的是{growth_best.get('name')}（{_pct(growth_best.get('growth'))}）；"
            if growth_best else "本次没有完整的营收增速样本；"
        ) + (
            f"营业利润率最高的是{margin_best.get('name')}（{_pct(margin_best.get('op_margin'))}）。"
            if margin_best else "本次没有完整的营业利润率样本。"
        ),
        "financial_risk": (
            "财务结构判断以已披露的 EV、净债务、利润率和数据质量为边界；"
            "缺失字段不视为零，也不据此推断偿债能力。"
        ),
        "data_quality": (
            "存在数据警告的公司：" + "、".join(quality_names)
            if quality_names else "未发现缺失值或负 PE/PB 等明显异常。"
        ),
        "positioning": (
            f"目标公司 {target.get('name')} 的 EV/Revenue 为 {_x(target.get('ev_revenue'))}，"
            f"EV/Gross Profit 为 {_x(target.get('ev_gross_profit'))}，"
            f"营收增速为 {_pct(target.get('growth'))}，营业利润率为 {_pct(target.get('op_margin'))}。"
            "综合定位应与上述中位数和同业表共同阅读。"
        ),
    }
    markdown = "\n\n".join(
        [
            "## 行业价值链与商业模式\n\n" + sections["value_chain"],
            "## 可比组分层与纳入理由\n\n" + sections["peer_scope"],
            "## 估值框架与倍数解释\n\n" + sections["valuation_framework"],
            "## 成长质量与盈利质量\n\n" + sections["growth_quality"],
            "## 财务结构与风险\n\n" + sections["financial_risk"],
            "## 数据缺口与口径警告\n\n" + sections["data_quality"],
            "## 综合定位\n\n" + sections["positioning"],
        ]
    )
    return {"sections": sections, "markdown": markdown}
