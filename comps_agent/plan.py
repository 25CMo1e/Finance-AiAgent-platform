"""Turn a free-text request into an explicit, inspectable analysis plan.

The pipeline must never answer a question about company A with a report about
company B. Everything downstream - which tickers get fetched, which medians are
computed, what the report is titled - is driven by the :class:`Plan` produced
here, so the plan can be logged, shown in the UI and corrected by the user.

Planning uses the LLM when a key is configured, with a deterministic heuristic
parser as the always-available fallback. When the two disagree the LLM wins on
names, the heuristics fill gaps, and the plan records which source was used.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from . import llm, web

# --------------------------------------------------------------------------- #
# Model
# --------------------------------------------------------------------------- #


@dataclass
class Entity:
    """A company mentioned in the request (target or comparable)."""

    name: str
    ticker: str | None = None
    listed: bool | None = None
    market: str = ""  # "US" / "CN" / "HK" / "其他" / "未上市" / ""
    note: str = ""

    @property
    def label(self) -> str:
        if self.ticker and self.name and self.name.upper() != self.ticker.upper():
            return f"{self.name}（{self.ticker}）"
        if self.ticker:
            return self.ticker
        if self.listed is False:
            return f"{self.name}（未上市）"
        return self.name


@dataclass
class Plan:
    target: Entity
    peers: list[Entity] = field(default_factory=list)
    sector: str = ""
    focus: list[str] = field(default_factory=list)
    source: str = "heuristic"  # "llm" / "heuristic" / "llm+heuristic"
    raw_prompt: str = ""
    warnings: list[str] = field(default_factory=list)
    doc_insight: dict = field(default_factory=dict)  # 目标公司提供材料的解读结果

    def summary(self) -> str:
        parts = [f"目标：{self.target.label}"]
        files = (self.doc_insight or {}).get("files") or []
        if files:
            readable = sum(1 for f in files if f.get("ok"))
            parts.append(f"材料：{readable}/{len(files)} 个文件可读")
        if self.sector:
            parts.append(f"赛道：{self.sector}")
        if self.peers:
            names = "、".join(p.label for p in self.peers)
            parts.append(f"可比组（{len(self.peers)}）：{names}")
        else:
            parts.append("可比组：未确定（将尝试联网搜索同业）")
        parts.append(f"解析方式：{self.source}")
        return "｜".join(parts)


# --------------------------------------------------------------------------- #
# Heuristic parsing
# --------------------------------------------------------------------------- #

_NAME_TICKER = re.compile(
    r"([A-Za-z][A-Za-z0-9&.\-]*(?:\s+[A-Za-z][A-Za-z0-9&.\-]*){0,3})\s*[（(]\s*([A-Z][A-Z0-9.\-]{0,5})\s*[）)]"
)
_TICKER_ONLY = re.compile(r"[（(]\s*([A-Z][A-Z0-9.\-]{0,5})\s*[）)]")
_CN_BEFORE_PEER = re.compile(
    r"(?:^|[，,。；;、\s的])([\u4e00-\u9fffA-Za-z0-9&.\-]{2,24}?)\s*的\s*"
    r"(?:同行|同业|可比|竞品|竞争对手)"
)
_VERB_LEAD = re.compile(
    r"(?:分析|研究|评估|看看|做一份|做|生成|出一份|帮我做|给我做|帮我分析|帮我|给我)"
    r"\s*([\u4e00-\u9fffA-Za-z0-9&.\-]{2,24}?)"
    r"(?=\s*(?:的|公司|集团|股份|控股|科技|（|\(|，|,|、|。|$))"
)
_PEER_LIST = re.compile(
    r"(?:同行|同业|可比公司|可比|竞品|竞争对手)[^。；;\n]{0,14}?(?:包括|有|是|：|:)\s*([^。；;\n]+)"
)
_TICKER_TOKEN = re.compile(r"\b([A-Z]{2,5})\b")
_LEAD_VERB = re.compile(
    r"^(?:请|麻烦|帮我|给我|我想|想要|需要|重点关注|重点|主要|聚焦于|聚焦|专注于|专注|"
    r"做一份|做|出一份|生成|分析|研究|评估|看看|对比|比较|关于|针对)+"
)
_TAIL_NOUN = re.compile(r"(?:公司|集团|股份|控股)+$")
_PEER_STOPWORDS = {"哪些", "什么", "谁", "哪几家", "几家", "哪些公司", "同业", "同行", "对手"}
_PEER_SPLIT = re.compile(r"[，,、;；/]|(?:\s+和\s+)|(?:\s+与\s+)|(?:\s+及\s+)")
_STOPWORDS = {
    "EV", "GP", "PE", "PB", "PS", "ROE", "ROIC", "CAGR", "EBITDA", "AI", "IPO",
    "GAAP", "US", "HK", "CN", "MOAT", "DCF", "WACC", "Q1", "Q2", "Q3", "Q4",
}


def _split_peers(text: str) -> list[Entity]:
    """Parse a "可比公司包括 A、B（BBB）、C" style list into entities."""

    out: list[Entity] = []
    for chunk in _PEER_SPLIT.sub("、", text).split("、"):
        chunk = chunk.strip(" 　:：的等及")
        if not chunk:
            continue
        named = _NAME_TICKER.search(chunk)
        if named:
            out.append(Entity(name=named.group(1).strip(), ticker=named.group(2).upper()))
            continue
        name = _strip_name(chunk)
        if not (2 <= len(name) <= 24):
            continue
        if name in _PEER_STOPWORDS or name.startswith(("这家", "这些", "哪些", "有哪些")):
            continue
        ticker = name.upper() if re.fullmatch(r"[A-Z][A-Z0-9.\-]{1,5}", name) else None
        out.append(Entity(name=name, ticker=ticker))
    return out


def _strip_name(raw: str) -> str:
    """Drop leading request verbs ("分析X" -> "X") and trailing corporate nouns."""

    name = (raw or "").strip(" 　,，。；;:：、的")
    for _ in range(3):
        cleaned = _LEAD_VERB.sub("", name).strip(" 　,，。；;:：、")
        if cleaned == name:
            break
        name = cleaned
    trimmed = _TAIL_NOUN.sub("", name)
    if len(trimmed) >= 2:
        name = trimmed
    return name.strip()


def _norm_name(name: str) -> str:
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]", "", (name or "").lower())


# Names that describe the *task* rather than a company. When the request itself
# did not name a target, the material is allowed to supply one.
_GENERIC_TARGETS = {
    "未识别目标", "同行", "同业", "可比", "可比公司", "可比公司分析", "竞品", "竞争对手",
    "同行分析", "同业分析", "可比分析", "竞争分析", "对比分析", "分析", "公司", "该公司",
    "目标公司", "标的公司", "标的", "这家公司",
}

_GENERIC_TOKENS = (
    "分析", "对比", "比较", "评估", "研究", "一份", "帮我", "给我", "看看", "生成",
    "做", "公司", "同行", "同业", "可比", "竞品", "竞争", "目标", "标的", "这家",
    "该公司", "的", "请", "麻烦", "我想", "需要",
)


def _is_generic_target(name: str) -> bool:
    cleaned = _strip_name(name or "")
    if len(cleaned) < 2 or cleaned in _GENERIC_TARGETS:
        return True
    rest = cleaned
    for token in _GENERIC_TOKENS:
        rest = rest.replace(token, "")
    return len(rest.strip()) < 2


def _dedupe_keys(ent: Entity) -> set[str]:
    keys = set()
    if ent.ticker:
        keys.add("t:" + ent.ticker.upper())
    if ent.name:
        keys.add("n:" + _norm_name(ent.name))
    return keys


def _add_peer(peers: list[Entity], seen: set[str], ent: Entity) -> None:
    """Append a peer unless the same company (by ticker *or* by name) is there."""

    keys = _dedupe_keys(ent)
    if keys & seen:
        return
    peers.append(ent)
    seen.update(keys)


def heuristic_parse(prompt: str) -> Plan:
    """Rule-based extraction of target + peers + sector, with no network/LLM."""

    text = (prompt or "").strip()
    warnings: list[str] = []

    entities: list[Entity] = []
    for m in _NAME_TICKER.finditer(text):
        entities.append(Entity(name=m.group(1).strip(), ticker=m.group(2).upper()))

    target: Entity | None = None
    if entities:
        target = entities[0]
    else:
        m = _CN_BEFORE_PEER.search(text) or _VERB_LEAD.search(text)
        if m:
            target = Entity(name=_strip_name(m.group(1)))

    if target is None:
        # Last resort: a bare US-style ticker mentioned in the request.
        for tok in _TICKER_TOKEN.findall(text):
            if tok.upper() not in _STOPWORDS:
                target = Entity(name=tok.upper(), ticker=tok.upper())
                break

    if target is None:
        target = Entity(name=text[:24] or "未识别目标")
        warnings.append("未能从需求中识别出明确的目标公司，请写成「XX公司的同行分析」。")

    peers: list[Entity] = []
    seen: set[str] = set(_dedupe_keys(target))
    for ent in entities[1:]:
        _add_peer(peers, seen, ent)

    for m in _PEER_LIST.finditer(text):
        for ent in _split_peers(m.group(1)):
            _add_peer(peers, seen, ent)

    sector = ""
    m = re.search(r"([\u4e00-\u9fffA-Za-z0-9/]{2,16})(?:赛道|行业|板块|领域)", text)
    if m:
        sector = m.group(1)
    else:
        m = re.search(r"(?:赛道|行业|板块|领域)[为是：:]\s*([\u4e00-\u9fffA-Za-z0-9/]{2,16})", text)
        if m:
            sector = m.group(1)
    sector = _strip_name(sector)

    focus = [k for k in ("EV/Revenue", "EV/GP", "EV/Gross Profit", "Rule of 40", "毛利率", "增速") if k in text]

    return Plan(
        target=target,
        peers=peers,
        sector=sector,
        focus=focus,
        source="heuristic",
        raw_prompt=text,
        warnings=warnings,
    )


# --------------------------------------------------------------------------- #
# LLM parsing + merge
# --------------------------------------------------------------------------- #


def _entity_from_dict(d: dict) -> Entity | None:
    if not isinstance(d, dict):
        return None
    name = str(d.get("name") or "").strip()
    ticker = str(d.get("ticker") or "").strip().upper() or None
    if not name and not ticker:
        return None
    listed = d.get("listed")
    return Entity(
        name=name or (ticker or ""),
        ticker=ticker,
        listed=bool(listed) if isinstance(listed, bool) else None,
        market=str(d.get("market") or "").strip(),
        note=str(d.get("note") or "").strip(),
    )


def llm_parse(prompt: str) -> Plan | None:
    data = llm.parse_plan(prompt)
    if not data:
        return None
    target = _entity_from_dict(data.get("target") or {})
    if target is None:
        return None
    peers: list[Entity] = []
    for item in data.get("peers") or []:
        ent = _entity_from_dict(item)
        if ent is not None:
            peers.append(ent)
    focus = [str(f).strip() for f in (data.get("focus") or []) if str(f).strip()]
    return Plan(
        target=target,
        peers=peers,
        sector=str(data.get("sector") or "").strip(),
        focus=focus,
        source="llm",
        raw_prompt=prompt,
    )


def parse(prompt: str, use_llm: bool = True) -> Plan:
    """Build the analysis plan, preferring the LLM and falling back to rules."""

    base = heuristic_parse(prompt)
    if not use_llm or not llm.available():
        if use_llm and not llm.available():
            base.warnings.append("未配置 DeepSeek API key，使用规则解析（可比组可能不完整）。")
        return _finalise(base)

    smart = llm_parse(prompt)
    if smart is None:
        base.warnings.append("模型解析失败，已回退到规则解析。")
        return _finalise(base)

    merged = smart
    merged.source = "llm"
    # Heuristics fill in whatever the model left empty.
    if not merged.sector and base.sector:
        merged.sector = base.sector
    if not merged.focus:
        merged.focus = base.focus
    # Dedupe on both ticker *and* normalised name: the model may return
    # 科大讯飞（SZ002230）while the request text only says 科大讯飞.
    seen: set[str] = set()
    for peer in merged.peers:
        seen |= _dedupe_keys(peer)
    for ent in base.peers:
        _add_peer(merged.peers, seen, ent)
    # Drop the target if the model also listed it as a peer.
    tkeys = _dedupe_keys(merged.target)
    merged.peers = [p for p in merged.peers if not (_dedupe_keys(p) & tkeys)]
    merged.warnings.extend(base.warnings)
    return _finalise(merged)


def _finalise(plan: Plan) -> Plan:
    """Resolve missing US tickers against the SEC registrant list.

    走工具注册表（``us_ticker_lookup``），因此这次外部校验同样会留下审计记录。
    """

    from . import tools

    for entity in [plan.target, *plan.peers]:
        entity.ticker = _normalise_ticker(entity.ticker)

    if plan.target.ticker is None and plan.target.name:
        ticker = tools.value("us_ticker_lookup", name=plan.target.name)
        if ticker:
            plan.target.ticker = ticker
            plan.target.market = plan.target.market or "US"
    for peer in plan.peers:
        if peer.ticker is None and peer.name:
            ticker = tools.value("us_ticker_lookup", name=peer.name)
            if ticker:
                peer.ticker = ticker
                peer.market = peer.market or "US"
    return plan


_CN_SUFFIX = {"SZ": "sz", "SH": "sh", "BJ": "bj"}


def _normalise_ticker(ticker: str | None) -> str | None:
    """统一代码格式：Wind 风格 ``002230.SZ`` / ``600519.SH`` / ``00700.HK`` → 平台格式。

    模型常给出带后缀的代码（Wind/Choice 习惯），而 SEC 只认裸代码、腾讯自选股
    只认带市场前缀的代码；这里统一成后者，避免同一家公司在不同链路里互相错位。
    """

    if not ticker:
        return ticker
    raw = str(ticker).strip().upper().replace(" ", "")
    if "." in raw:
        body, _, suffix = raw.partition(".")
        if suffix in _CN_SUFFIX and body.isdigit():
            return _CN_SUFFIX[suffix] + body.zfill(6)
        if suffix == "HK" and body.isdigit():
            return "hk" + body.zfill(5)
        if suffix in ("US", "O", "N") and body.isalpha():
            return body  # 美股：去掉交易所后缀
    if raw.startswith(("SH", "SZ", "BJ", "HK")) and raw[2:].isdigit():
        prefix, digits = raw[:2].lower(), raw[2:]
        return prefix + (digits.zfill(5) if prefix == "hk" else digits.zfill(6))
    if raw.isdigit() and len(raw) == 6:
        # 裸 6 位数字：沪市 6/9 开头，深市 0/3 开头，北交所 4/8 开头
        if raw[0] in "69":
            return "sh" + raw
        if raw[0] in "03":
            return "sz" + raw
        if raw[0] in "48":
            return "bj" + raw
    return ticker


# --------------------------------------------------------------------------- #
# Target-provided material
# --------------------------------------------------------------------------- #


def apply_document_insight(plan: Plan, insight) -> Plan:
    """Fold the reading of the target's own material into the plan.

    The material is first-party, so it can (a) identify the target when the
    request itself did not name one, and (b) contribute same-industry companies
    as comparable candidates. When the material describes a *different*
    company than the request, the request wins and the mismatch is recorded as
    a warning rather than silently swapping the target.
    """

    data = insight.to_dict() if hasattr(insight, "to_dict") else dict(insight or {})
    if not data:
        return plan
    plan.doc_insight = data

    target = dict(data.get("target") or {})
    doc_name = str(target.get("name") or "").strip()
    doc_ticker = str(target.get("ticker") or "").strip().upper() or None

    undetermined = (
        not plan.target.name
        or _is_generic_target(plan.target.name)
        or any("未能从需求中识别" in w for w in plan.warnings)
    )
    if doc_name or doc_ticker:
        if undetermined:
            plan.target = Entity(
                name=doc_name or (doc_ticker or ""),
                ticker=doc_ticker,
                listed=target.get("listed") if isinstance(target.get("listed"), bool) else None,
                market=str(target.get("market") or "").strip(),
                note="目标公司识别自所提供材料",
            )
            plan.warnings = [w for w in plan.warnings if "未能从需求中识别" not in w]
            plan.warnings.append(
                f"需求里没有写清目标公司，已按材料采用「{plan.target.name}」；请核对。"
            )
        elif _norm_name(doc_name) != _norm_name(plan.target.name):
            same_company = bool(doc_ticker) and ("t:" + doc_ticker) in _dedupe_keys(plan.target)
            if not same_company:
                plan.warnings.append(
                    f"材料介绍的是「{doc_name}」，与需求里的目标「{plan.target.name}」不一致；"
                    "已按需求的目标分析，材料仅作参考。"
                )

    target_keys = _dedupe_keys(plan.target)
    seen: set[str] = set(target_keys)
    by_key: dict[str, Entity] = {}
    for peer in plan.peers:
        for key in _dedupe_keys(peer):
            seen.add(key)
            by_key[key] = peer

    added = 0
    for item in (data.get("companies") or []):
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        ticker = str(item.get("ticker") or "").strip().upper() or None
        if not name and not ticker:
            continue
        relation = str(item.get("relation") or "").strip()
        memo = str(item.get("note") or "").strip()
        tag = "｜".join(x for x in (relation, memo) if x)
        note = (tag + "（来自目标公司材料）") if tag else "来自目标公司材料"
        ent = Entity(
            name=name or (ticker or ""),
            ticker=ticker,
            listed=item.get("listed") if isinstance(item.get("listed"), bool) else None,
            note=note,
        )
        keys = _dedupe_keys(ent)
        if keys & target_keys:
            continue
        existing = next((by_key[k] for k in keys if k in by_key), None)
        if existing is not None:
            if "来自目标公司材料" not in existing.note:
                existing.note = (existing.note + " " + note).strip()
            continue
        if len(plan.peers) >= 12:
            break
        _add_peer(plan.peers, seen, ent)
        for key in keys:
            by_key[key] = ent
        added += 1

    if added:
        plan.warnings.append(
            f"已从目标公司材料补充 {added} 家同行业公司到可比组，请人工确认是否纳入。"
        )
    return plan
