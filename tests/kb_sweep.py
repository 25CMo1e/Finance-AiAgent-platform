"""检索参数扫描：验证 RRF 权重 / 精确匹配加权 / 向量相似度阈值是否有实测收益。

用法：

    .venv/bin/python -m tests.kb_sweep

结论只对 ``tests/kb_corpus.py`` 这套**小型合成语料**成立，不能外推。
扫描的目的是：默认参数要么有实测依据，要么保持中性（不加权）。
"""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path
from unittest import mock

from comps_agent import kb

from . import kb_corpus, kb_compare

SETTINGS: list[tuple[str, dict]] = [
    ("默认（RRF k=60，等权，无阈值）", {}),
    ("BM25 权重 1.2", {"KB_RRF_BM25_WEIGHT": "1.2"}),
    ("BM25 权重 1.5", {"KB_RRF_BM25_WEIGHT": "1.5"}),
    ("BM25 权重 2.0", {"KB_RRF_BM25_WEIGHT": "2.0"}),
    ("OR 放宽降权 0.9", {"KB_RRF_BM25_OR_WEIGHT": "0.9"}),
    ("OR 放宽降权 0.7", {"KB_RRF_BM25_OR_WEIGHT": "0.7"}),
    ("OR 放宽降权 0.5", {"KB_RRF_BM25_OR_WEIGHT": "0.5"}),
    ("OR 放宽降权 0.3", {"KB_RRF_BM25_OR_WEIGHT": "0.3"}),
    ("OR 降权 0.5 + BM25 权重 1.2", {"KB_RRF_BM25_OR_WEIGHT": "0.5",
                                     "KB_RRF_BM25_WEIGHT": "1.2"}),
    ("精确匹配 +0.005", {"KB_EXACT_MATCH_BONUS": "0.005"}),
    ("精确匹配 +0.010", {"KB_EXACT_MATCH_BONUS": "0.010"}),
    ("向量相似度阈值 0.30", {"KB_VECTOR_MIN_SCORE": "0.30"}),
    ("向量相似度阈值 0.45", {"KB_VECTOR_MIN_SCORE": "0.45"}),
    ("BM25 权重 1.5 + 阈值 0.30", {"KB_RRF_BM25_WEIGHT": "1.5",
                                   "KB_VECTOR_MIN_SCORE": "0.30"}),
]


def build_corpus(root: Path) -> Path:
    corpus = root / "corpus"
    kb_dir = root / "kb"
    files = kb_corpus.materialize(corpus)
    for group in kb_corpus.groups():
        kb.index([str(files[name]) for name in group["files"]], kb_dir=kb_dir,
                 level=group["level"], project=group["project"])
    return kb_dir


def main() -> int:
    root = Path(tempfile.mkdtemp(prefix="kb-sweep-"))
    try:
        kb_dir = build_corpus(root)
        header = (f"{'参数设置':<26}{'关键词MRR':>10}{'语义MRR':>10}{'全体MRR':>10}"
                  f"{'关键词R@5':>10}{'语义R@5':>10}")
        print(header)
        print("-" * len(header))
        for label, env in SETTINGS:
            with mock.patch.dict(os.environ, env):
                report = kb_compare.compare(
                    kb_dir, keyword=kb_corpus.KEYWORD_QUERIES,
                    semantic=kb_corpus.SEMANTIC_QUERIES, top_k=5)
            print(f"{label:<26}"
                  f"{report['keyword']['hybrid']['mrr']:>10.2f}"
                  f"{report['semantic']['hybrid']['mrr']:>10.2f}"
                  f"{report['all']['hybrid']['mrr']:>10.2f}"
                  f"{report['keyword']['hybrid']['recall']:>10.2f}"
                  f"{report['semantic']['hybrid']['recall']:>10.2f}")
    finally:
        shutil.rmtree(root, ignore_errors=True)
    return 0


if __name__ == "__main__":  # pragma: no cover - 手工实验入口
    raise SystemExit(main())
