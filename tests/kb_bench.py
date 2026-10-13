"""性能/内存实测：模型加载、索引、三种检索模式的延迟与峰值内存。

    .venv/bin/python -m tests.kb_bench

在同一台机器（MacBook Air，16GB）上跑出的数值用于判断瓶颈在哪，
不是基准测试承诺。
"""

from __future__ import annotations

import os
import resource
import shutil
import sys
import tempfile
import time
from pathlib import Path

from comps_agent import embedding, kb

from . import kb_corpus


def _rss_mb() -> float:
    """当前进程峰值 RSS（MB）。macOS 上 ru_maxrss 单位是字节，Linux 是 KB。"""

    value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return value / (1024 * 1024) if value > 10_000_000 else value / 1024


def _timed(label: str, fn, *args, **kwargs):
    start = time.perf_counter()
    out = fn(*args, **kwargs)
    seconds = time.perf_counter() - start
    print(f"{label:<34}{seconds:>8.3f} s   RSS峰值 {_rss_mb():>7.1f} MB")
    return out


def main() -> int:
    print(f"python {sys.version.split()[0]}｜cpu 逻辑核 {os.cpu_count()}")
    cfg = embedding.config()
    print(f"模型 {cfg.model}｜batch {cfg.batch_size}｜device {cfg.device}｜max_chars {cfg.max_chars}")

    root = Path(tempfile.mkdtemp(prefix="kb-bench-"))
    try:
        corpus = root / "corpus"
        files = kb_corpus.materialize(corpus)
        kb_dir = root / "kb"

        _timed("首次加载模型（含 import torch）", embedding.encoder, cfg)
        _timed("再次取用（进程内缓存）", embedding.encoder, cfg)

        start = time.perf_counter()
        stats = []
        for group in kb_corpus.groups():
            stats.append(kb.index([str(files[name]) for name in group["files"]],
                                  kb_dir=kb_dir, level=group["level"],
                                  project=group["project"]))
        elapsed = time.perf_counter() - start
        print(f"{'首次索引（含全部向量）':<34}{elapsed:>8.3f} s   RSS峰值 {_rss_mb():>7.1f} MB")

        chunks = int((stats[0].get("vectors") or {}).get("chunks") or 0) if stats else 0
        chunks = int(kb.stats(kb_dir)["chunks"])
        embedded = sum(int((item.get("vectors") or {}).get("embedded") or 0) for item in stats)
        if chunks:
            print(f"  向量：{chunks} 块，新算 {embedded} 条，"
                  f"平均 {elapsed / max(chunks, 1) * 1000:.1f} ms/块（含一次性开销）")

        _timed("重复索引（全命中哈希，不编码）",
               lambda: kb.index([str(corpus)], kb_dir=kb_dir,
                                level="internal", project="office-demo"))

        queries = ([query for query, _ in kb_corpus.KEYWORD_QUERIES]
                   + [query for query, _ in kb_corpus.SEMANTIC_QUERIES])
        for mode in ("bm25", "vector", "hybrid"):
            start = time.perf_counter()
            for query in queries:
                kb.search(query, kb_dir=kb_dir, top_k=5, retrieval=mode)
            per_query = (time.perf_counter() - start) / len(queries)
            print(f"{'单次检索 ' + mode:<34}{per_query * 1000:>8.1f} ms  RSS峰值 {_rss_mb():>7.1f} MB")

        _timed("重建全部向量（force）", lambda: kb.reindex_vectors(kb_dir, force=True))
        status = kb.vector_status(kb_dir, probe=True)
        vectors_kb = status["vectors"] * (status["dim"] or 0) * 4 / 1024
        print(f"状态：ready={status['ready']} coverage={status['coverage']} dim={status['dim']}")
        print(f"索引库：{(kb_dir / 'index.db').stat().st_size / 1024:.0f} KB"
              f"（{status['chunks']} 块，向量裸数据 {vectors_kb:.0f} KB）")
    finally:
        shutil.rmtree(root, ignore_errors=True)
    return 0


if __name__ == "__main__":  # pragma: no cover - 手工实测入口
    raise SystemExit(main())
