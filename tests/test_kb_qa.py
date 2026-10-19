"""知识库问答（kb_qa）测试：检索 → 引用 → 生成/降级。

不发任何真实网络请求：需要"模型不可用/被拦截"的场景一律打桩。
"""

from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from comps_agent import embedding, kb, kb_qa, llm

from . import kb_corpus

VECTOR_READY, VECTOR_REASON = embedding.available()
needs_vector = unittest.skipUnless(VECTOR_READY, f"本地向量不可用：{VECTOR_REASON}")


class KbQaCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = Path(tempfile.mkdtemp(prefix="kb-qa-"))
        cls.files = kb_corpus.materialize(cls.tmp / "corpus")
        cls.kb_dir = cls.tmp / "kb"          # 知识库根目录（下面按分类分开存）
        office = kb.ensure_project(cls.kb_dir, "office-demo")
        kb.index([str(cls.files["2025年报摘要.md"]), str(cls.files["风控审核意见.docx"])],
                 kb_dir=office)
        other = kb.ensure_project(cls.kb_dir, "投后-其他")
        kb.index([str(cls.files["其他项目_投后底稿.md"])], kb_dir=other)

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.tmp, ignore_errors=True)


class TestRetrievalAndCitations(KbQaCase):
    def test_excerpt_mode_returns_original_text_with_sources(self) -> None:
        """关掉模型时：只返回原文片段，并要求带来源，不许编结论。"""

        out = kb_qa.ask("应收账款周转天数", kb_dir=self.kb_dir, top_k=3, use_llm=False)
        self.assertEqual(out["answer_source"], "excerpts")
        self.assertTrue(out["citations"], "必须带引用")
        self.assertIn("没有生成结论", out["answer"])
        for cite in out["citations"]:
            self.assertTrue(cite["source"])
            self.assertTrue(cite["text"])
            self.assertIsInstance(cite["index"], int)
        self.assertEqual([c["index"] for c in out["citations"]],
                         list(range(1, len(out["citations"]) + 1)))

    def test_empty_question_is_reported(self) -> None:
        out = kb_qa.ask("   ", kb_dir=self.kb_dir)
        self.assertEqual(out["answer_source"], "none")
        self.assertIn("请输入问题", out["answer"])

    def test_no_hits_is_explicit_not_fabricated(self) -> None:
        out = kb_qa.ask("量子计算芯片的量产良率是多少", kb_dir=self.kb_dir, top_k=3,
                        retrieval="bm25", use_llm=True)
        if out["hits"] == 0:
            self.assertEqual(out["answer_source"], "none")
            self.assertIn("没有检索到", out["answer"])
            self.assertEqual(out["citations"], [])

    def test_context_is_numbered(self) -> None:
        hits = [
            {"source": "甲.md", "section": "经营", "text": "营业收入 12 万元", "path": "/x/甲.md"},
            {"source": "乙.md", "section": "", "text": "应收账款 5 万元", "path": "/x/乙.md"},
        ]
        context, citations = kb_qa.build_context(hits)
        self.assertIn("[1] 来源：甲.md（经营）", context)
        self.assertIn("[2] 来源：乙.md", context)
        self.assertEqual([c["index"] for c in citations], [1, 2])

    def test_scope_limits_search_to_one_knowledge_base(self) -> None:
        out = kb_qa.ask("应收账款周转天数", kb_dir=self.kb_dir, top_k=5,
                        scope="投后-其他", use_llm=False)
        self.assertTrue(out["citations"])
        self.assertEqual({cite["project"] for cite in out["citations"]}, {"投后-其他"})
        office = kb_qa.ask("应收账款周转天数", kb_dir=self.kb_dir, top_k=5,
                           scope="office-demo", use_llm=False)
        self.assertTrue(office["citations"])
        self.assertEqual({cite["project"] for cite in office["citations"]}, {"office-demo"})

    def test_unknown_scope_is_reported_not_silently_global(self) -> None:
        out = kb_qa.ask("应收账款周转天数", kb_dir=self.kb_dir, top_k=5,
                        scope="不存在的分类", use_llm=False)
        self.assertEqual(out["hits"], 0)
        self.assertEqual(out["answer_source"], "none")
        self.assertTrue(any("分类" in w for w in out["warnings"]))


class TestGenerationFallbacks(KbQaCase):
    def test_missing_api_key_falls_back_to_excerpts(self) -> None:
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "", "OPENAI_API_KEY": ""}):
            out = kb_qa.ask("应收账款", kb_dir=self.kb_dir, top_k=3, use_llm=True)
        self.assertEqual(out["answer_source"], "excerpts")
        self.assertIn("未配置模型", out["answer"])

    def test_llm_answer_uses_citations(self) -> None:
        """模型可用时：把编号后的上下文交给模型，并保留引用列表。"""

        captured = {}

        def fake_answer(question, context, **kwargs):
            captured["question"] = question
            captured["context"] = context
            captured["scope"] = kwargs
            return "2025 年营业收入 12,480 万元 [1]。"

        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "sk-test"}), \
             mock.patch.object(llm, "answer_from_context", side_effect=fake_answer):
            out = kb_qa.ask("2025 年营业收入", kb_dir=self.kb_dir, top_k=3, use_llm=True)
        self.assertEqual(out["answer_source"], "llm")
        self.assertIn("[1]", out["answer"])
        self.assertIn("[1] 来源：", captured["context"], "上下文必须按编号给出")
        self.assertIn("2025", captured["question"])
        self.assertTrue(out["citations"], "即使由模型生成，也必须保留引用列表")

    def test_prompt_wrapper_marks_call_as_internal(self) -> None:
        """真正发请求的那一层：带上【参考资料】标记，且 scope=internal。"""

        with mock.patch.object(llm, "_chat", return_value="ok") as chat:
            out = llm.answer_from_context("去年营收?", "[1] 来源：甲.md\n营业收入 1 万元")
        self.assertEqual(out, "ok")
        messages, kwargs = chat.call_args[0][0], chat.call_args[1]
        self.assertIn("【参考资料】", messages[1]["content"])
        self.assertIn("【问题】", messages[1]["content"])
        self.assertEqual(kwargs.get("scope"), "internal")
        self.assertIn("完全依据", messages[0]["content"])
        self.assertIn("不得编造", messages[0]["content"])

    def test_citations_mark_which_ones_the_answer_used(self) -> None:
        """引用清单是召回结果；要标出哪几条真的被答案用到（用户最容易误解的地方）。"""

        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "sk-test"}), \
             mock.patch.object(llm, "answer_from_context",
                               return_value="资料只提到了一处口径 [1]。"):
            out = kb_qa.ask("应收账款周转天数", kb_dir=self.kb_dir, top_k=4, use_llm=True)
        self.assertEqual(out["answer_source"], "llm")
        self.assertTrue(out["citations"], "这个查询应当有命中")
        self.assertEqual(out["used_count"], 1)
        self.assertEqual([c["used"] for c in out["citations"]],
                         [c["index"] == 1 for c in out["citations"]])

    def test_excerpt_mode_counts_every_citation_as_used(self) -> None:
        out = kb_qa.ask("应收账款", kb_dir=self.kb_dir, top_k=3, use_llm=False)
        self.assertEqual(out["used_count"], len(out["citations"]))
        self.assertTrue(all(c["used"] for c in out["citations"]))

    def test_data_boundary_block_degrades_without_egress(self) -> None:
        """数据边界拦截时必须退回原文片段，且不能真的发出请求。"""

        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "sk-test",
                                          "KB_BLOCK_INTERNAL_EGRESS": "1"}), \
             mock.patch.object(llm.urllib.request, "urlopen",
                               side_effect=AssertionError("不该发出网络请求")):
            out = kb_qa.ask("应收账款", kb_dir=self.kb_dir, top_k=3, use_llm=True)
        self.assertEqual(out["answer_source"], "excerpts")
        self.assertIn("数据边界", out["answer"])
        self.assertTrue(out["citations"])
        self.assertTrue(any("数据边界" in w for w in out["warnings"]))

    @needs_vector
    def test_retrieval_mode_is_reported(self) -> None:
        out = kb_qa.ask("客户回款情况恶化", kb_dir=self.kb_dir, top_k=3,
                        retrieval="hybrid", use_llm=False)
        self.assertEqual(out["retrieval"], "hybrid")
        self.assertTrue(out["vector"]["used"], "混合模式下向量应被真正用到")
        self.assertEqual(out["vector"]["coverage"], 1.0)


if __name__ == "__main__":  # pragma: no cover
    unittest.main(verbosity=2)
