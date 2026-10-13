"""BM25 / 向量 / 混合（RRF）三种检索方式的对照评测。

评测集是 ``tests/kb_corpus.py`` 里的合成语料 + 金标来源文件，**很小**，
结论只能当"初步验证"，不能当成生产召回率。指标定义写在这里，避免口径含糊：

* Recall@k：答案文件出现在前 k 条结果里的查询占比；
* MRR@k：第一条命中答案文件的排名取倒数后的平均值（未命中记 0）。
"""

from __future__ import annotations

from pathlib import Path
from typing import Iterable, Sequence

from comps_agent import kb


def _accepted(entry) -> frozenset[str]:
    if isinstance(entry, (tuple, list, set, frozenset)):
        return frozenset(str(item) for item in entry)
    return frozenset({str(entry)})


def evaluate(mode: str, queries: Sequence[tuple], kb_dir: Path, top_k: int = 5) -> dict:
    """按检索模式跑一组查询，返回 Recall@k / MRR@k 与逐条明细。"""

    details = []
    hits_at_k = 0
    reciprocal = 0.0
    for query, expected in queries:
        accepted = _accepted(expected)
        error = ""
        try:
            result = kb.search(query, kb_dir=Path(kb_dir), top_k=top_k, retrieval=mode)
        except Exception as exc:  # noqa: BLE001 - 评测要如实记录"这条模式下跑不动"
            result, error = {"hits": [], "retrieval": "error"}, f"{type(exc).__name__}: {exc}"
        names = [Path(hit.get("path", "")).name for hit in result.get("hits", [])]
        rank = next((index for index, name in enumerate(names, start=1) if name in accepted), None)
        if rank is not None:
            hits_at_k += 1
            reciprocal += 1.0 / rank
        details.append({
            "query": query,
            "expected": sorted(accepted),
            "rank": rank,
            "top": names,
            "retrieval": result.get("retrieval", ""),
            "warnings": result.get("warnings") or [],
            "error": error,
        })
    total = len(queries) or 1
    return {
        "mode": mode,
        "n": len(queries),
        "recall": hits_at_k / total,
        "mrr": reciprocal / total,
        "details": details,
    }


def compare(kb_dir: Path, *, keyword: Iterable[tuple], semantic: Iterable[tuple],
            top_k: int = 5) -> dict:
    """对关键词型 / 语义型两组查询，分别比较 bm25、vector、hybrid。"""

    keyword = list(keyword)
    semantic = list(semantic)
    out: dict = {"top_k": top_k, "keyword": {}, "semantic": {}, "all": {}}
    for mode in ("bm25", "vector", "hybrid"):
        out["keyword"][mode] = evaluate(mode, keyword, kb_dir, top_k)
        out["semantic"][mode] = evaluate(mode, semantic, kb_dir, top_k)
        out["all"][mode] = evaluate(mode, keyword + semantic, kb_dir, top_k)
    return out


def format_table(report: dict) -> str:
    """把对照结果排成一张可直接贴进报告的文本表。"""

    lines = []
    for group_label, key in (("关键词型查询（10 条）", "keyword"),
                             ("语义型查询（6 条）", "semantic"),
                             ("全部查询（16 条）", "all")):
        lines.append(f"{group_label}（Top-{report['top_k']}）")
        lines.append(f"{'模式':<10}{'Recall@5':>10}{'MRR@5':>10}   未命中查询")
        for mode in ("bm25", "vector", "hybrid"):
            data = report[key][mode]
            missed = [d["query"] for d in data["details"] if d["rank"] is None]
            lines.append(f"{mode:<10}{data['recall']:>10.2f}{data['mrr']:>10.2f}   "
                         + ("、".join(missed) if missed else "—"))
        lines.append("")
    return "\n".join(lines)
