"""解析质量：乱码文本不得入库、不得当原文引用、不得塞给模型。

背景（真实事故）：PDF 用子集字体/CID 编码时，内置兜底解析抽出来的是"字形码"，
看着有内容其实是乱码。它被索引后，问答会把乱码当"原文引用"返回，模型只能回答
"无法辨识"。这组用例把这条链路堵死。
"""

from __future__ import annotations

import shutil
import sqlite3
import tempfile
import unittest
import os
from pathlib import Path
from unittest import mock

from comps_agent import documents, kb, kb_qa

try:      # numpy 不是硬依赖：系统 Python 下向量相关用例会跳过，其余用例照常跑
    import numpy as np
except ImportError:  # pragma: no cover
    np = None  # type: ignore[assignment]

GOOD_ZH = ("意言科技 2025 年营业收入 12,480 万元，毛利率 42.6%，"
           "下游客户付款周期由 45 天延长至 92 天。")
GOOD_EN = ("Emily Aiken eaiken@ucsd.edu. Research interests: development "
           "economics, machine learning, and public policy evaluation.")


def garbage_text(chars: int = 400) -> str:
    """模拟"字形码"乱码：控制字符 + 私用区码位混着少量字母。"""

    body = "".join(chr(0x01 + (i % 20)) for i in range(chars))
    return (body[: chars // 2] + "".join(chr(0xE000 + (i % 50)) for i in range(chars // 4))
            + "abc" + body[: chars // 4])


def repeat_line_pdf(line: str, times: int = 40) -> bytes:
    """文字层里只有一行重复文本的 PDF（模拟扫描全能王那种纯水印文字层）。"""

    raw = (line * times).encode("latin-1", "replace")
    stream = b"BT /F1 12 Tf 50 700 Td (" + raw + b") Tj ET"
    return (b"%PDF-1.4\n1 0 obj\n<< /Type /Page >>\nendobj\n"
            b"4 0 obj\n<< /Length " + str(len(stream)).encode() + b" >>\nstream\n"
            + stream + b"\nendstream\nendobj\n%%EOF\n")


def fake_glyph_pdf(payload: str) -> bytes:
    """一个能让内置兜底解析器抽出（乱码）文本的最小 PDF。"""

    raw = payload.encode("latin-1", "replace")
    stream = b"BT /F1 12 Tf 50 700 Td (" + raw + b") Tj ET"
    return (b"%PDF-1.4\n1 0 obj\n<< /Type /Page >>\nendobj\n"
            b"4 0 obj\n<< /Length " + str(len(stream)).encode() + b" >>\nstream\n"
            + stream + b"\nendstream\nendobj\n%%EOF\n")


class TestTextQuality(unittest.TestCase):
    def test_good_text_is_readable(self) -> None:
        for text in (GOOD_ZH, GOOD_EN):
            quality = documents.text_quality(text)
            self.assertTrue(quality["readable"], quality)
            self.assertEqual(quality["reason"], "")

    def test_glyph_garbage_is_not_readable(self) -> None:
        quality = documents.text_quality(garbage_text())
        self.assertFalse(quality["readable"])
        self.assertGreater(quality["bad_ratio"], documents.TEXT_BAD_RATIO_LIMIT)
        self.assertIn("坏字符", quality["reason"])

    def test_empty_is_not_readable(self) -> None:
        self.assertFalse(documents.text_quality("")["readable"])
        self.assertFalse(documents.text_quality("   \n")["readable"])

    def test_real_world_samples(self) -> None:
        """真实踩坑样本的特征值（写死在这里，防止阈值被无意改坏）。"""

        # 兜底解析真实 PDF 得到的乱码：坏字符 20%~80%
        self.assertFalse(documents.text_quality("(PLO\\\x03$LNHQ\x03HDLNHQ#XFVG" * 20)["readable"])
        # 正常中文年报段落
        self.assertTrue(documents.text_quality(GOOD_ZH * 3)["readable"])


class TestParseGate(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="kb-quality-"))
        # 这组用例断言的是「本地解析失败」时的行为；本机 .env 里若配了远程 OCR，
        # 会把乱码样本救回来，让断言失去意义。这里显式关掉兜底。
        env = mock.patch.dict(os.environ, {"COMPS_OCR_URL": ""})
        env.start()
        self.addCleanup(env.stop)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_garbled_pdf_is_rejected_not_indexed(self) -> None:
        path = self.tmp / "garbled.pdf"
        path.write_bytes(fake_glyph_pdf(garbage_text(600)))
        doc = documents.read_document(path)
        self.assertFalse(doc.ok, "乱码解析结果必须判为失败")
        self.assertTrue("解码" in doc.note or "质量" in doc.note, doc.note)
        self.assertIn("OCR", doc.note)
        self.assertIn("pypdf", doc.note)

        kb_dir = self.tmp / "kb"
        stats = kb.index([str(path)], kb_dir=kb_dir, vectors=False)
        self.assertEqual(stats["chunks"], 0, "乱码不得写入索引")
        self.assertEqual(stats["low_quality"], 1)
        with sqlite3.connect(kb_dir / "index.db") as con:
            note = con.execute("SELECT note FROM documents").fetchone()[0]
        self.assertTrue("解码" in note or "质量" in note, note)
        result = kb.search("意言科技", kb_dir=kb_dir, retrieval="bm25")
        self.assertEqual(result["hits"], [], "库里不该有可命中的乱码内容")

    def test_good_text_still_indexed(self) -> None:
        path = self.tmp / "ok.md"
        path.write_text(GOOD_ZH, encoding="utf-8")
        kb_dir = self.tmp / "kb"
        stats = kb.index([str(path)], kb_dir=kb_dir, vectors=False)
        self.assertGreater(stats["chunks"], 0)
        self.assertEqual(stats["low_quality"], 0)
        self.assertTrue(kb.search("毛利率", kb_dir=kb_dir, retrieval="bm25")["hits"])

    def test_parser_change_triggers_reparse(self) -> None:
        """装了解析库（或改了抽取逻辑）后，原文没变也要重新解析。"""

        path = self.tmp / "ok.md"
        path.write_text(GOOD_ZH, encoding="utf-8")
        kb_dir = self.tmp / "kb"
        with mock.patch.object(kb, "parser_signature", return_value="parse-v2+naive"):
            first = kb.index([str(path)], kb_dir=kb_dir, vectors=False)
            self.assertEqual(first["added"], 1)
            again = kb.index([str(path)], kb_dir=kb_dir, vectors=False)
            self.assertEqual(again["skipped"], 1, "解析器没变时应跳过")
        with mock.patch.object(kb, "parser_signature", return_value="parse-v2+pypdf"):
            third = kb.index([str(path)], kb_dir=kb_dir, vectors=False)
        self.assertEqual(third["reparsed"], 1)
        self.assertEqual(third["updated"], 1)
        self.assertEqual(third["skipped"], 0)
        self.assertEqual(third["chunks"], first["chunks"], "重新解析不应重复累加块")

    def test_read_document_tool_drops_garbled_text(self) -> None:
        """上传材料这条路（read_document 工具）也不能把乱码正文返回给模型。"""

        from comps_agent import tools

        path = self.tmp / "garbled.pdf"
        path.write_bytes(fake_glyph_pdf(garbage_text(600)))
        payload = tools._read_document_payload(str(path))  # noqa: SLF001
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["text"], "")
        self.assertTrue("质量" in payload["note"] or "解码" in payload["note"], payload["note"])


class TestWatermarkOnlyText(unittest.TestCase):
    """回归：文字层里只有「扫描全能王」这类水印时，不得被判成"解析成功"。

    真实事故：43 页的增资协议，pypdf 只抽出 428 个字符、全是水印。字符干净得很，
    质检满分通过，于是真正的报表内容一个字都没进来，而 OCR 永远不会被触发。
    """

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="kb-watermark-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        env = mock.patch.dict(os.environ, {"COMPS_OCR_URL": ""})
        env.start()
        self.addCleanup(env.stop)

    def test_density_rule_catches_watermark_pages(self) -> None:
        watermark = "扫描全能王 创建\n" * 40
        ok, why = documents.text_plausibility(watermark, 43)
        self.assertFalse(ok, why)
        self.assertIn("每页平均", why)

    def test_repetition_rule_works_without_page_count(self) -> None:
        """连页数都拿不到（没装 pypdf 时走兜底解析）也要能识别出来。"""

        watermark = "扫描全能王 创建\n" * 40
        ok, why = documents.text_plausibility(watermark, 0)
        self.assertFalse(ok, why)
        self.assertIn("重复", why)

    def test_normal_documents_still_pass(self) -> None:
        body = ("意言科技 2025 年营业收入 12,480 万元，毛利率 42.6%，"
                "下游客户付款周期由 45 天延长至 92 天。") * 20
        self.assertTrue(documents.text_plausibility(body, 8)[0])

    def test_mostly_dash_table_is_not_a_false_positive(self) -> None:
        """表格里大量重复的「无」不能把正常文档误判掉——用字种类多就不算水印。"""

        body = ("表=资产负债表 | 公司=意言科技 | 指标=商誉 | 期间=2025A | 数值=无\n" * 30
                + "意言科技 2025 年营业收入 12,480 万元，毛利率 42.6%，应收账款周转天数 92 天。\n" * 5)
        self.assertTrue(documents.text_plausibility(body, 6)[0])

    def test_empty_text_is_not_judged(self) -> None:
        self.assertTrue(documents.text_plausibility("", 43)[0])

    def test_watermark_pdf_is_not_accepted_as_text(self) -> None:
        """端到端：水印型 PDF 不能静默通过，必须留下明确的说明。"""

        from comps_agent import ocr

        path = self.tmp / "watermark.pdf"
        path.write_bytes(repeat_line_pdf("CamScanner "))
        with mock.patch.object(ocr, "enabled", return_value=False):
            doc = documents.read_document(path)
        self.assertFalse(doc.ok)
        self.assertIn("存疑", doc.note)

    def test_gui_diagnostic_uses_the_same_gate(self) -> None:
        """诊断页（OCR 测试页）必须和生产链路用同一把尺子。

        真实事故：诊断页自己抄了一份判定，只查字符不查内容，于是水印件在页面上
        显示"本地解析可用、已跳过 OCR"，和真实行为完全对不上。
        """

        import base64

        from comps_agent import gui, ocr

        payload = {"files": [{"name": "watermark.pdf",
                              "data": base64.b64encode(repeat_line_pdf("CamScanner ")).decode()}]}
        with mock.patch.object(ocr, "enabled", return_value=False):
            res = gui._ocr_test(payload)  # noqa: SLF001
        self.assertFalse(res["local"]["ok"])
        self.assertIn("存疑", res["local"]["reason"])
        self.assertIn("pages", res["local"])


@unittest.skipIf(np is None, "需要 numpy（向量检索路径）")
class TestOrFallbackNoise(unittest.TestCase):
    """回归：没有精确命中时，BM25 放宽匹配(OR)的低置信结果不得压过向量命中。

    真实事故：问「马世博的学历和专业是什么」，一份 Snowflake 报告只因含「的/和/业」
    就被 BM25 排第 1，并与向量第 1 名在 RRF 里同分（都取 1/(60+1)），最终排在引用第 1 条。
    这里用假向量把两种命中的分数固定下来，断言默认配置下向量命中在前。
    """

    DIM = 8

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="kb-noise-"))
        self.kb_dir = self.tmp / "kb"
        self.files = self.tmp / "files"
        self.files.mkdir(parents=True)
        # noise.md：与查询只共享一个虚词「的」，语义上与问题无关
        (self.files / "noise.md").write_text(
            "这 的 报 告 说 的 是 别 的 事 情，的 的 的 的 的 的 的 的 的 的 的 的。", encoding="utf-8")
        # target.md：真正的语义目标，用英文写 → 中文查询在词面上完全匹配不到它
        (self.files / "target.md").write_text(
            "Candidate education: master's degree in computer science; research focus on "
            "machine learning and data mining.", encoding="utf-8")
        kb.index([str(self.files)], kb_dir=self.kb_dir, vectors=False)

        # 直接写入确定的假向量：target 与查询完全同向，noise 完全正交
        cfg = kb.retrieval_config()["embedding"]
        target_vec = np.zeros(self.DIM, dtype="float32"); target_vec[0] = 1.0
        noise_vec = np.zeros(self.DIM, dtype="float32"); noise_vec[1] = 1.0
        with sqlite3.connect(self.kb_dir / "index.db") as con:
            for title, vec in (("target", target_vec), ("noise", noise_vec)):
                chunk_id = con.execute(
                    "SELECT c.chunk_id FROM chunks c JOIN documents d ON d.id=c.doc_id"
                    " WHERE d.title=?", (title,)).fetchone()[0]
                con.execute(
                    "INSERT OR REPLACE INTO chunk_vectors"
                    "(chunk_id,doc_id,model_key,dim,vec,created_at,updated_at)"
                    " VALUES(?,0,?,?,?, '', '')",
                    (chunk_id, cfg.model_key, self.DIM, vec.tobytes()))
            con.commit()
        self.query_vec = target_vec.reshape(1, -1)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _search(self, query: str, **env) -> dict:
        # KB_VECTOR_TOP_K=1：模拟"无关文档根本进不了向量候选"的真实情形
        env.setdefault("KB_VECTOR_TOP_K", "1")
        with mock.patch.dict(os.environ, env), \
             mock.patch.object(kb.embedding, "available", return_value=(True, "")), \
             mock.patch.object(kb.embedding, "embed_query", return_value=self.query_vec):
            return kb.search(query, kb_dir=self.kb_dir, top_k=2)

    def test_vector_hit_outranks_or_fallback_noise(self) -> None:
        result = self._search("马世博的学历和专业是什么")
        self.assertEqual(result["bm25_mode"], "or", "前提：没有精确命中，走的是 OR 放宽")
        names = [Path(hit["path"]).name for hit in result["hits"]]
        self.assertEqual(names[0], "target.md", f"向量命中应当排第一，实际 {names}")
        self.assertEqual(result["hits"][0]["vector_rank"], 1)

    def test_without_discount_the_noise_can_win(self) -> None:
        """把降权关掉就复现旧行为 —— 证明这条测试真的在测那个开关。"""

        result = self._search("马世博的学历和专业是什么", KB_RRF_BM25_OR_WEIGHT="1.0")
        names = [Path(hit["path"]).name for hit in result["hits"]]
        self.assertEqual(names[0], "noise.md", f"关闭降权后应复现噪声胜出，实际 {names}")


class TestQaGuard(unittest.TestCase):
    """就算库里已经躺着乱码（老版本索引），问答也不能把它当原文引出来。"""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="kb-qa-quality-"))
        self.kb_dir = self.tmp / "kb"
        self.kb_dir.mkdir(parents=True)
        con = kb._connect(self.kb_dir)  # noqa: SLF001 - 故意注入老版本的乱码数据
        con.execute(
            "INSERT INTO documents(path,title,kind,size,mtime,hash,level,project,owner,"
            "note,indexed_at,parser) VALUES('/x/bad.pdf','bad','pdf',1,0,'h','internal','','','',"
            "'2026-01-01 00:00:00','parse-v1')")
        text = garbage_text(500)
        cur = con.execute("INSERT INTO chunks(doc_id,seq,section,kind,text,chunk_id)"
                          " VALUES(1,0,'','text',?,?)", (text, kb._chunk_id("text", "", text)))
        con.execute("INSERT INTO fts(rowid,seg) VALUES(?,?)",
                    (int(cur.lastrowid), kb._seg_for_index(text)))
        con.commit()
        con.close()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_garbled_hits_are_not_sent_to_model(self) -> None:
        with mock.patch("comps_agent.llm.answer_from_context") as fake:
            out = kb_qa.ask("马世博是谁", kb_dir=self.kb_dir, top_k=4, retrieval="bm25")
        if out["hits"] == 0:      # 分词可能没命中，那也应当是"无命中"而不是乱码
            self.assertEqual(out["answer_source"], "none")
            return
        self.assertEqual(out["answer_source"], "unreadable")
        self.assertIn("无法正常识别", out["answer"])
        self.assertIn("OCR", out["answer"])
        self.assertEqual(out["citations"][0]["source"], "bad")
        self.assertTrue(any("可读性过低" in w for w in out["warnings"]))
        fake.assert_not_called()


if __name__ == "__main__":  # pragma: no cover
    unittest.main(verbosity=2)
