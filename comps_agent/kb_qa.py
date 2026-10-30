"""知识库问答：本地检索（BM25 + 向量）→ 带引用的回答。

分层很薄，但三件事必须分清：

1. **检索**用 :func:`comps_agent.kb.search`（内部已做权限过滤与 RRF 融合）；
2. **生成**只允许用检索到的资料，且走 ``scope="internal"``，受数据边界开关约束；
3. **降级**要如实：模型不可用/被拦截时，直接把原文片段当答案返回，并说明原因，
   不编造答案、不假装是模型结论。

回答里统一带 ``citations``（编号、来源文件、章节、片段），便于人工复核。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Optional

from . import documents, kb, llm

DEFAULT_TOP_K = 5
CONTEXT_CHARS = 600          # 送进模型的单个片段长度
MAX_CONTEXT_CHUNKS = 8       # 即使 top_k 更大，也不无限膨胀上下文
MAX_AGGREGATE_CHUNKS = 100   # 精确枚举结果的上限，不按普通 Top-K 截断


def _snippet(hit: dict, limit: int = 240) -> str:
    text = (hit.get("text") or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit] + "…"


def build_context(hits: list[dict],
                  max_chunks: int = MAX_CONTEXT_CHUNKS) -> tuple[str, list[dict]]:
    """把命中片段编号成 [1][2]…，返回 (给模型的上下文, 引用列表)。"""

    blocks: list[str] = []
    citations: list[dict] = []
    for index, hit in enumerate(hits[:max_chunks], start=1):
        source = hit.get("source") or Path(hit.get("path", "")).name
        section = hit.get("section") or ""
        project = hit.get("project") or ""
        label = f"{source}（{section}）" if section else source
        if project:
            label = f"{project} / {label}"
        blocks.append(f"[{index}] 来源：{label}\n{hit.get('text', '')}")
        citations.append({
            "index": index,
            "source": source,
            "section": section,
            "project": project,
            "kind": hit.get("kind", ""),
            "path": hit.get("path", ""),
            "chunk_id": hit.get("chunk_id", ""),
            "text": hit.get("text", ""),
            "snippet": _snippet(hit),
            "score": hit.get("score"),
            "bm25_rank": hit.get("bm25_rank"),
            "vector_rank": hit.get("vector_rank"),
        })
    return "\n\n".join(blocks), citations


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


def _fallback_answer(citations: list[dict], reason: str) -> str:
    """模型不可用时的兜底：只列原文，不生成结论。"""

    if not citations:
        return "知识库中没有找到相关内容。可以换一种说法，或先把相关文件上传到知识库。"
    lines = [f"（{reason}）没有生成结论，以下是知识库中检索到的原文片段，请人工判读：", ""]
    for cite in citations:
        label = f"{cite['source']}（{cite['section']}）" if cite["section"] else cite["source"]
        if cite.get("project"):
            label = f"{cite['project']} / {label}"
        lines.append(f"[{cite['index']}] {label}")
        lines.append(cite["snippet"])
        lines.append("")
    return "\n".join(lines).strip()


def ask(question: str, kb_dir: Path = kb.DEFAULT_KB_DIR, *, scope: str = "",
        top_k: int = DEFAULT_TOP_K, retrieval: Optional[str] = None,
        use_llm: bool = True) -> dict:
    """检索 + 生成。``scope`` 为空 = 全局搜索（所有分类知识库）。"""

    question = (question or "").strip()
    if not question:
        return {"question": "", "answer": "请输入问题。", "answer_source": "none",
                "citations": [], "hits": 0, "retrieval": "none", "warnings": ["问题为空"],
                "vector": {}, "llm": {"used": False, "error": "问题为空"}}

    result = kb.search_scope(question, kb_root=Path(kb_dir), scope=scope or "",
                             top_k=max(1, int(top_k)),
                             retrieval=retrieval, snippet_chars=CONTEXT_CHARS)
    hits = result.get("hits") or []
    aggregate = result.get("aggregate")
    context_limit = (min(len(hits), MAX_AGGREGATE_CHUNKS)
                     if aggregate else MAX_CONTEXT_CHUNKS)
    context, citations = build_context(hits, max_chunks=context_limit)
    warnings = list(result.get("warnings") or [])

    answer = ""
    answer_source = "none"
    llm_info: dict = {"used": False, "model": "", "error": ""}
    quality = documents.text_quality("\n".join(hit.get("text", "") for hit in hits)) if hits else None
    if aggregate and not hits:
        answer = _aggregate_answer(aggregate, citations)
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
            from .llm import _config

            llm_info["model"] = _config()["model"]
            answer = llm.answer_from_context(question, context)
            if answer.strip():
                answer_source = "llm"
            else:
                answer = _fallback_answer(citations, "未配置模型 API Key")
                answer_source = "excerpts"
        except Exception as exc:  # noqa: BLE001 - 边界拦截/网络失败都要降级而不是报错
            llm_info["error"] = f"{type(exc).__name__}: {exc}"
            blocked = "数据边界" in str(exc)
            answer = _fallback_answer(
                citations,
                "模型调用被数据边界策略拦截" if blocked else "模型调用失败")
            answer_source = "excerpts"
            warnings.append(llm_info["error"][:200])

    # 标注"哪几条引用真的被回答用到"：引用清单是**召回结果**，不等于答案依据。
    # 模型按提示词要求用 [n] 标注依据，所以从答案里反解；只给原文片段时全部算用到。
    used: set[int] = set()
    if answer_source == "llm":
        used = {int(n) for n in re.findall(r"\[(\d+)\]", answer) if n.isdigit()}
    elif answer_source in ("excerpts", "exact"):
        used = {cite["index"] for cite in citations}
    for cite in citations:
        cite["used"] = cite["index"] in used

    return {
        "question": question,
        "answer": answer,
        "answer_source": answer_source,     # llm / excerpts / none
        "query_mode": result.get("query_mode", "rag"),
        "aggregate": aggregate,
        "citations": citations,
        "used_count": sum(1 for cite in citations if cite["used"]),
        "hits": len(hits),
        "retrieval": result.get("retrieval", ""),
        "bm25_mode": result.get("mode", ""),
        "vector": result.get("vector") or {},
        "quality": quality,
        "warnings": warnings,
        "llm": llm_info,
        "kb_dir": str(kb_dir),
        "scope": result.get("scope", ""),
        "projects": result.get("projects", 0),
    }
