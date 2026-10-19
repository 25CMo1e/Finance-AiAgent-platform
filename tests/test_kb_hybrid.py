"""知识库混合检索测试：回归 / 增量一致性 / 语义与混合对照 / 权限与审计。

运行（推荐用项目虚拟环境，向量相关用例才会真正执行）：

    .venv/bin/python -m unittest discover -s tests -v

用没有装 torch 的解释器跑也不会报错：向量相关用例会以明确的 skip 说明跳过，
BM25 回归用例照常执行 —— 这正是"向量关闭时 BM25 完整可用"的验证方式之一。
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from comps_agent import embedding, kb, tools

from . import kb_corpus, kb_compare

TOP_K = 5
ROOT = Path(kb.__file__).resolve().parent.parent
VECTOR_READY, VECTOR_REASON = embedding.available()
needs_vector = unittest.skipUnless(VECTOR_READY, f"本地向量不可用：{VECTOR_REASON}")


def _names(result: dict) -> list[str]:
    return [Path(hit.get("path", "")).name for hit in result.get("hits", [])]


def _accepted(entry) -> set[str]:
    """金标来源可以是单个文件名，也可以是"任意一个都算对"的元组。"""

    if isinstance(entry, (tuple, list, set, frozenset)):
        return {str(item) for item in entry}
    return {str(entry)}


class KbCase(unittest.TestCase):
    """公共脚手架：把合成语料按项目分类分别入库（每类一个独立知识库）。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = Path(tempfile.mkdtemp(prefix="kb-test-"))
        cls.corpus_dir = cls.tmp / "corpus"
        cls.root = cls.tmp / "kb"
        cls.files = kb_corpus.materialize(cls.corpus_dir)
        cls.projects: dict[str, Path] = {}
        cls.materials: dict[str, Path] = {}
        cls.index_stats = []
        for group in kb_corpus.groups():
            dest = kb.ensure_project(cls.root, group["project"])
            materials = dest / kb.MATERIALS_DIRNAME
            cls.projects[group["project"]] = dest
            cls.materials[group["project"]] = materials
            for name in group["files"]:
                target = materials / name
                shutil.move(str(cls.files[name]), str(target))
                cls.files[name] = target
            cls.index_stats.append(kb.index([str(materials)], kb_dir=dest))
        cls.kb_dir = cls.projects["office-demo"]      # 主库：多数用例只关心它

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def search(self, query: str, **kwargs) -> dict:
        kwargs.setdefault("top_k", TOP_K)
        return kb.search_scope(query, kb_root=self.root, **kwargs)

    def search_in(self, scope: str, query: str, **kwargs) -> dict:
        kwargs.setdefault("top_k", TOP_K)
        return kb.search_scope(query, kb_root=self.root, scope=scope, **kwargs)

    def materials_dir(self, project: str = "office-demo") -> str:
        return str(self.materials[project])


class TestKeywordRegression(KbCase):
    """A. 回归：原有 10 个关键词查询必须继续命中（BM25 模式与默认混合模式都要过）。"""

    def test_keyword_queries_bm25_only(self) -> None:
        failures = []
        for query, expected in kb_corpus.KEYWORD_QUERIES:
            result = self.search(query, retrieval="bm25")
            if not (_accepted(expected) & set(_names(result))):
                failures.append((query, expected, _names(result)))
        self.assertEqual(failures, [], f"BM25 回归失败：{failures}")

    def test_keyword_queries_default_mode(self) -> None:
        """默认（混合）模式下，精确匹配不能被向量召回挤掉。"""

        failures = []
        for query, expected in kb_corpus.KEYWORD_QUERIES:
            result = self.search(query)
            if not (_accepted(expected) & set(_names(result))):
                failures.append((query, expected, _names(result), result.get("retrieval")))
        self.assertEqual(failures, [], f"混合模式下关键词查询失败：{failures}")

    def test_hit_fields_keep_source_metadata(self) -> None:
        result = self.search("应收账款周转天数", retrieval="bm25")
        self.assertTrue(result["hits"], "应当有命中")
        for hit in result["hits"]:
            for key in ("text", "section", "kind", "source", "path", "score", "chunk_id"):
                self.assertIn(key, hit)
            self.assertTrue(hit["chunk_id"], "chunk_id 是向量关联的稳定键，不能为空")
            self.assertTrue(Path(hit["path"]).exists(), "来源文件必须存在")

    def test_empty_query_is_reported_not_faked(self) -> None:
        result = self.search("   ")
        self.assertEqual(result["hits"], [])
        self.assertEqual(result["mode"], "empty")
        self.assertIn("warnings", result)

    def test_stats_reports_vector_block(self) -> None:
        data = kb.overview(self.root)
        self.assertGreaterEqual(data["documents"], len(kb_corpus.TEXT_FILES))
        self.assertIn("vector", data)
        self.assertIn("coverage", data["vector"])
        self.assertEqual(len(data["projects"]), 2)


class TestIncrementalAndConsistency(KbCase):
    """C. 增量与一致性：重复索引、改文件、删文件、孤儿向量。"""

    def test_repeat_index_does_not_duplicate(self) -> None:
        before = kb.stats(self.kb_dir)
        stats = kb.index([self.materials_dir()], kb_dir=self.kb_dir)
        after = kb.stats(self.kb_dir)
        self.assertEqual(before["chunks"], after["chunks"], "重复索引不得产生重复 chunk")
        self.assertEqual(stats["added"], 0)
        self.assertEqual(stats["chunks"], 0)
        vector_stats = stats["vectors"]
        if VECTOR_READY:
            self.assertEqual(vector_stats["pending_before"], 0)
            self.assertEqual(vector_stats["embedded"], 0, "未变化的块不得重算向量")
            self.assertTrue(vector_stats["ok"])
            self.assertEqual(vector_stats["coverage"], 1.0)
        else:
            self.assertFalse(vector_stats["ok"], "向量不可用时必须如实报告失败")
            self.assertTrue(vector_stats["error"], "失败必须带可读原因")

    @needs_vector
    def test_modified_file_reuses_unchanged_vectors(self) -> None:
        before = kb.stats(self.kb_dir)
        target = self.files["行业研究_半导体设备.md"]
        target.write_text(
            kb_corpus.INDUSTRY_NOTE + "\n## 补充\n\n新增一条测试段落：设备交付集中在下半年。\n",
            encoding="utf-8")
        stats = kb.index([str(target)], kb_dir=self.kb_dir)
        after = kb.stats(self.kb_dir)
        self.assertEqual(stats["updated"], 1)
        self.assertLess(after["chunks"], before["chunks"] + 5, "块数不得翻倍")
        self.assertGreaterEqual(stats["vectors"]["reused"], 1,
                                "未变化的块应复用已有向量")
        self.assertLess(stats["vectors"]["embedded"], stats["vectors"]["chunks"],
                        "只有实际变化的块需要重算")
        hit = kb.search("设备交付集中在下半年", kb_dir=self.kb_dir, top_k=3,
                        retrieval="bm25")
        self.assertIn("行业研究_半导体设备.md", _names(hit))
        # 复位，避免影响其它用例
        target.write_text(kb_corpus.INDUSTRY_NOTE, encoding="utf-8")
        kb.index([str(target)], kb_dir=self.kb_dir)

    @needs_vector
    def test_deleted_file_removes_chunks_and_vectors(self) -> None:
        target = self.files["机密_风控底稿.md"]
        backup = target.read_text(encoding="utf-8")
        deleted_name = target.name
        target.unlink()
        stats = kb.index([self.materials_dir()], kb_dir=self.kb_dir)
        # 目录入库只覆盖到该目录下现存文件；机密目录也在同一目录下，删除应被清理
        self.assertIsInstance(stats["removed"], int)
        result = self.search("ZQ-7391")
        # 稠密检索对无关查询也会返回"最接近"的片段，所以判据是：
        # 结果里不能再出现被删除文件的来源或内容，而不是"必须一条不返回"。
        self.assertNotIn(deleted_name, _names(result), "删除后不得再返回该文件")
        self.assertFalse(any("ZQ-7391" in hit["text"] for hit in result["hits"]))
        with sqlite3.connect(self.kb_dir / "index.db") as con:
            gone = con.execute("SELECT COUNT(*) FROM documents WHERE path LIKE ?",
                               (f"%{deleted_name}",)).fetchone()[0]
        self.assertEqual(gone, 0, "删除的文件不应还留在 documents 表")
        with sqlite3.connect(self.kb_dir / "index.db") as con:
            orphans = con.execute(
                "SELECT COUNT(*) FROM chunk_vectors WHERE chunk_id NOT IN"
                " (SELECT chunk_id FROM chunks)").fetchone()[0]
        self.assertEqual(orphans, 0, "chunk 删除后不得留下孤儿向量")
        target.write_text(backup, encoding="utf-8")
        kb.index([str(target)], kb_dir=self.kb_dir)

    @needs_vector
    def test_orphan_vectors_are_repaired(self) -> None:
        con = kb._connect(self.kb_dir)  # noqa: SLF001 - 故意注入脏数据
        con.execute(
            "INSERT OR REPLACE INTO chunk_vectors"
            "(chunk_id,doc_id,model_key,dim,vec,created_at,updated_at)"
            " VALUES('deadbeef',0,?,512,?, '', '')",
            (embedding.config().model_key, b"\x00" * (512 * 4)))
        con.commit()
        con.close()
        outcome = kb.reindex_vectors(self.kb_dir)
        self.assertGreaterEqual(outcome["stats"]["orphan_removed"], 1)
        self.assertEqual(outcome["status"]["coverage"], 1.0)

    def test_vector_disabled_keeps_bm25_working(self) -> None:
        with mock.patch.dict(os.environ, {"KB_VECTOR_ENABLED": "0"}):
            result = self.search("应收账款", top_k=3)
            self.assertTrue(result["hits"], "关闭向量后 BM25 必须照常可用")
            self.assertEqual(result["retrieval"], "bm25")
            self.assertTrue(any("关闭" in w or "降级" in w for w in result["warnings"])
                            or result["vector"]["used"] is False)
            with mock.patch.object(embedding, "embed_query",
                                   side_effect=AssertionError("关闭向量后不得调用本地模型")):
                again = self.search("应收账款", top_k=3)
                self.assertTrue(again["hits"])


@needs_vector
class TestVectorIndexState(KbCase):
    """D. 向量索引状态、覆盖率、失败降级、模型切换。"""

    def test_status_ready_and_complete(self) -> None:
        status = kb.vector_status(self.kb_dir)
        self.assertTrue(status["enabled"])
        self.assertTrue(status["ready"], status)
        self.assertEqual(status["pending"], 0)
        self.assertEqual(status["stale_vectors"], 0)
        self.assertEqual(status["coverage"], 1.0)
        self.assertEqual(status["dim"], 512)

    def test_embedding_failure_is_visible_and_retryable(self) -> None:
        with mock.patch.object(embedding.LocalEncoder, "encode",
                               side_effect=RuntimeError("模拟向量化失败")):
            outcome = kb.reindex_vectors(self.kb_dir, force=True)
        stats = outcome["stats"]
        self.assertFalse(stats["ok"], "失败不得被吞掉")
        self.assertIn("模拟向量化失败", stats["error"])
        self.assertLess(stats["coverage"], 1.0)
        status = kb.vector_status(self.kb_dir)
        self.assertFalse(status["ready"])
        self.assertEqual(status["last_run_ok"], "0")
        self.assertIn("模拟向量化失败", status["last_error"])
        # 不完整时仍要能用（BM25 降级），且要如实报告没用到向量
        fallback = self.search_in("office-demo", "应收账款")
        self.assertTrue(fallback["hits"])
        self.assertEqual(fallback["retrieval"], "bm25")
        self.assertTrue(any("向量" in w for w in fallback["warnings"]))
        # 重试：只补缺失部分，最终一致
        retry = kb.reindex_vectors(self.kb_dir)
        self.assertTrue(retry["stats"]["ok"])
        self.assertEqual(retry["stats"]["coverage"], 1.0)
        self.assertEqual(kb.vector_status(self.kb_dir)["pending"], 0)

    def test_explicit_vector_mode_raises_when_unavailable(self) -> None:
        with mock.patch.dict(os.environ, {"KB_VECTOR_ENABLED": "0"}):
            with self.assertRaises(embedding.EmbeddingUnavailable):
                self.search("应收账款", retrieval="vector")

    def test_model_switch_never_mixes_vectors(self) -> None:
        original = kb.vector_status(self.kb_dir)
        other = "BAAI/bge-small-zh-v1.5-alt-test"
        with mock.patch.dict(os.environ, {"KB_EMBEDDING_MODEL": other}):
            status = kb.vector_status(self.kb_dir)
            self.assertNotEqual(status["stored_model_key"], status["model_key"])
            self.assertFalse(status["ready"], "模型切换后旧向量不得被当成可用")
            with sqlite3.connect(self.kb_dir / "index.db") as con:
                keys = {row[0] for row in con.execute("SELECT DISTINCT model_key FROM chunk_vectors")}
            self.assertNotIn(status["model_key"], keys)
            outcome = kb.reindex_vectors(self.kb_dir)
            self.assertTrue(outcome["stats"]["ok"])
            self.assertEqual(outcome["stats"]["coverage"], 1.0)
            with sqlite3.connect(self.kb_dir / "index.db") as con:
                keys = {row[0] for row in con.execute("SELECT DISTINCT model_key FROM chunk_vectors")}
            self.assertEqual(keys, {kb.vector_status(self.kb_dir)["model_key"]},
                             "同一库里不得混用两个模型的向量")
            self.assertGreaterEqual(outcome["stats"]["stale_removed"], 0)
        # 恢复到原模型，并保证原模型向量重新可用
        restored = kb.reindex_vectors(self.kb_dir)
        self.assertTrue(restored["stats"]["ok"])
        self.assertEqual(kb.vector_status(self.kb_dir)["stored_model_key"],
                         original["model_key"])

    def test_incomplete_coverage_is_reported(self) -> None:
        with sqlite3.connect(self.kb_dir / "index.db") as con:
            con.execute("DELETE FROM chunk_vectors WHERE chunk_id IN"
                        " (SELECT chunk_id FROM chunk_vectors LIMIT 3)")
            con.commit()
        status = kb.vector_status(self.kb_dir)
        self.assertGreater(status["pending"], 0)
        self.assertFalse(status["ready"])
        result = self.search_in("office-demo", "应收账款周转天数")
        self.assertTrue(any("不完整" in w for w in result["warnings"]),
                        f"不完整必须显式告警：{result['warnings']}")
        self.assertTrue(result["hits"], "不完整时仍可用 BM25 部分")
        kb.reindex_vectors(self.kb_dir)
        self.assertEqual(kb.vector_status(self.kb_dir)["pending"], 0)

    def test_corrupt_vector_dimension_is_not_used(self) -> None:
        with sqlite3.connect(self.kb_dir / "index.db") as con:
            con.execute("UPDATE chunk_vectors SET dim=8, vec=? WHERE chunk_id IN"
                        " (SELECT chunk_id FROM chunk_vectors LIMIT 1)",
                        (b"\x00" * 32,))
            con.commit()
        result = self.search_in("office-demo", "应收账款")
        self.assertFalse(result["vector"]["used"], "维度不一致时不得伪造向量结果")
        self.assertTrue(any("维度" in w for w in result["warnings"]))
        self.assertTrue(result["hits"], "关键词路径仍应返回结果")
        corrupted = kb.vector_status(self.kb_dir)
        self.assertGreaterEqual(corrupted["corrupt_vectors"], 1)
        self.assertFalse(corrupted["ready"], "坏向量必须让状态变为不可用")
        outcome = kb.reindex_vectors(self.kb_dir)
        self.assertEqual(outcome["status"]["coverage"], 1.0)
        self.assertEqual(outcome["status"]["corrupt_vectors"], 0)
        self.assertTrue(outcome["status"]["ready"])
        repaired = self.search_in("office-demo", "应收账款")
        self.assertTrue(repaired["vector"]["used"], "修复后向量召回应恢复")


@needs_vector
class TestSecurityIsolation(KbCase):
    """D. 隔离：分类知识库在混合（含向量）路径上互相不可见。"""

    def test_scope_blocks_same_text_other_project(self) -> None:
        result = self.search_in("office-demo", "客户付款周期延长 结算节奏放缓", top_k=10)
        self.assertTrue(result["hits"])
        self.assertEqual(result["retrieval"], "hybrid",
                         "该查询应真正走混合路径，否则测不到向量隔离")
        for hit in result["hits"]:
            self.assertNotIn("其他项目_投后底稿.md", hit["path"])
        # 全局搜索才会看到另一个分类里的同义内容（说明隔离确实来自分类库）
        everything = self.search("客户付款周期延长 结算节奏放缓", top_k=10)
        self.assertIn("其他项目_投后底稿.md", _names(everything))
        self.assertEqual({hit["project"] for hit in everything["hits"]},
                         {"office-demo", "other-project"})

    def test_each_category_has_its_own_database(self) -> None:
        office = self.projects["office-demo"]
        other = self.projects["other-project"]
        self.assertNotEqual(office, other)
        self.assertTrue((office / "index.db").is_file())
        self.assertTrue((other / "index.db").is_file())
        self.assertEqual(kb.project_name(office), "office-demo")
        listed = {item["name"]: item["documents"] for item in kb.list_projects(self.root)}
        self.assertEqual(set(listed), {"office-demo", "other-project"})
        with sqlite3.connect(office / "index.db") as con:
            names = [Path(row[0]).name for row in con.execute("SELECT path FROM documents")]
        self.assertFalse(any("其他项目" in name for name in names),
                         "别的分类的文件不能落进本分类的库")
        self.assertEqual(kb.overview(self.root)["documents"],
                         sum(item["documents"] for item in kb.list_projects(self.root)))

    def test_kind_filter_applies_to_vector_path(self) -> None:
        result = self.search_in("office-demo", "毛利率 审核意见", kind="table", top_k=10)
        self.assertTrue(result["hits"])
        for hit in result["hits"]:
            self.assertEqual(hit["kind"], "table")


class TestAudit(unittest.TestCase):
    """D. 审计：谁、何时、查了什么、命中哪些文件、用的哪种检索模式（不记正文）。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = Path(tempfile.mkdtemp(prefix="kb-audit-"))
        cls.files = kb_corpus.materialize(cls.tmp / "corpus")
        cls.root = cls.tmp / "kb"
        cls.kb_dir = kb.ensure_project(cls.root, "office-demo")
        # 审计日志指到临时目录：测试不该往生产 output/tool_calls.jsonl 里写记录。
        cls._audit_patch = mock.patch.object(tools, "AUDIT_LOG", cls.tmp / "audit.jsonl")
        cls._audit_patch.start()
        kb.index([str(cls.files["2025年报摘要.md"])], kb_dir=cls.kb_dir)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._audit_patch.stop()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _last_record(self) -> dict:
        lines = tools.AUDIT_LOG.read_text(encoding="utf-8").strip().splitlines()
        return json.loads(lines[-1])

    def test_kb_search_audit_has_caller_mode_and_files(self) -> None:
        tools.set_caller("sid-test-0001")
        outcome = tools.call("kb_search", query="应收账款周转天数", top_k=3,
                             retrieval="bm25", category="office-demo",
                             kb_dir=str(self.root))
        self.assertTrue(outcome["ok"])
        record = self._last_record()
        self.assertEqual(record["tool"], "kb_search")
        self.assertEqual(record["caller"], "sid-test-0001")
        self.assertEqual(record["retrieval"], "bm25")
        self.assertGreater(record["hit_count"], 0)
        self.assertTrue(record["hit_files"])
        raw = json.dumps(record, ensure_ascii=False)
        self.assertNotIn("下游客户的付款周期由上年平均", raw, "审计日志不得记录正文")

    def test_kb_vector_status_and_index_are_audited(self) -> None:
        outcome = tools.call("kb_vector", action="status", kb_dir=str(self.kb_dir))
        self.assertTrue(outcome["ok"])
        record = self._last_record()
        self.assertEqual(record["tool"], "kb_vector")
        self.assertEqual(record["action"], "status")
        self.assertIn("vector_coverage", record)
        self.assertIn("vector_ready", record)

    def test_unaudited_registry_call_still_returns_result(self) -> None:
        outcome = tools.call("kb_search", query="意言", top_k=2, audit=False,
                             kb_dir=str(self.kb_dir))
        self.assertTrue(outcome["ok"])


@needs_vector
class TestLocalOfflineLoading(unittest.TestCase):
    """D. 本地离线：模型从本地目录加载，且强制离线开关保持打开。"""

    def test_model_loads_offline_and_flags_stay_on(self) -> None:
        cfg = embedding.config()
        ok, reason = embedding.available(cfg, probe=True)
        self.assertTrue(ok, reason)
        self.assertTrue(Path(cfg.local_path).exists())
        self.assertEqual(os.environ.get("HF_HUB_OFFLINE"), "1")
        self.assertEqual(os.environ.get("TRANSFORMERS_OFFLINE"), "1")
        vector = embedding.embed_query("测试查询")
        self.assertEqual(vector.shape[1], embedding.encoder(cfg).dimension)

    def test_missing_model_gives_actionable_error(self) -> None:
        with mock.patch.dict(os.environ, {"KB_EMBEDDING_LOCAL_PATH": "/nonexistent/model-dir"}):
            ok, reason = embedding.available()
            self.assertFalse(ok)
            self.assertIn("download", reason)


@needs_vector
class TestEmptyKnowledgeBase(unittest.TestCase):
    """空知识库不该被报成"向量未就绪"——否则页面一打开就是一条看不懂的报错。"""

    def test_empty_kb_reports_ready_with_hint(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="kb-empty-"))
        try:
            status = kb.vector_status(tmp / "kb")
            self.assertTrue(status["ready"], status)
            self.assertEqual(status["chunks"], 0)
            self.assertEqual(status["pending"], 0)
            self.assertIn("空", status["reason"])
            self.assertTrue(status["enabled"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestDependencyDiagnostics(unittest.TestCase):
    """依赖缺失时的提示必须指向"换解释器"，而不是让人把依赖重复装一遍。

    这个用例在任何解释器下都会跑：它模拟"依赖没装"，而不是真的依赖缺失。
    """

    def test_missing_dependency_message_names_interpreter_and_venv(self) -> None:
        with mock.patch("importlib.util.find_spec", return_value=None):
            ok, reason = embedding.available()
        self.assertFalse(ok)
        for name in ("numpy", "torch", "sentence_transformers"):
            self.assertIn(name, reason)
        self.assertIn(sys.executable, reason, "必须写清当前是哪个解释器在跑服务")
        if (ROOT / ".venv" / "bin" / "python").exists():
            self.assertIn(".venv", reason, "项目 .venv 已存在时应提示换启动方式，而不是重装")
            self.assertIn("gui.py", reason)

    def test_status_reports_runtime_interpreter(self) -> None:
        status = embedding.status()
        self.assertIn("executable", status)
        self.assertIn("using_venv", status)
        self.assertEqual(status["python"], sys.version.split()[0])


class TestSchemaMigration(unittest.TestCase):
    """老库升级：没有 chunk_id 列的 index.db 必须能自动迁移并回填。"""

    def test_old_schema_is_migrated_and_backfilled(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="kb-migrate-"))
        try:
            kb_dir = tmp / "kb"
            kb_dir.mkdir(parents=True, exist_ok=True)
            con = sqlite3.connect(kb_dir / "index.db")
            con.executescript(
                "CREATE TABLE documents(id INTEGER PRIMARY KEY, path TEXT UNIQUE, title TEXT,"
                " kind TEXT, size INTEGER, mtime REAL, hash TEXT, level TEXT, project TEXT,"
                " owner TEXT, note TEXT, indexed_at TEXT);"
                "CREATE TABLE chunks(id INTEGER PRIMARY KEY, doc_id INTEGER, seq INTEGER,"
                " section TEXT, kind TEXT, text TEXT);"
                "CREATE VIRTUAL TABLE fts USING fts5(seg, tokenize='unicode61');"
                "INSERT INTO documents(path,title,kind,level,project,hash) VALUES"
                " ('/tmp/old.md','old','md','internal','legacy','h');"
                "INSERT INTO chunks(doc_id,seq,section,kind,text) VALUES(1,0,'','text','老库内容');"
                "INSERT INTO fts(rowid,seg) VALUES(1,'老 库 content');"
            )
            con.commit()
            con.close()

            migrated = kb._connect(kb_dir)  # noqa: SLF001 - 迁移是公开行为的一部分
            try:
                row = migrated.execute("SELECT chunk_id FROM chunks WHERE id=1").fetchone()
                self.assertTrue(row and row[0], "迁移必须回填 chunk_id")
                self.assertEqual(row[0], kb._chunk_id("text", "", "老库内容"))  # noqa: SLF001
            finally:
                migrated.close()
            result = kb.search("老库", kb_dir=kb_dir, retrieval="bm25")
            self.assertTrue(result["hits"], "迁移后老库仍应可检索")
            self.assertEqual(kb.search("老库", kb_dir=kb_dir)["retrieval"], "bm25",
                             "老库没有向量时，默认模式应如实报告降级为 BM25")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


@needs_vector
class TestMetricsComparison(KbCase):
    """C. 对照评测：BM25 单独 / 向量单独 / 混合，输出 Recall@5 与 MRR@5。"""

    def test_recall_and_mrr_comparison(self) -> None:
        report = kb_compare.compare(self.kb_dir, keyword=kb_corpus.KEYWORD_QUERIES,
                                   semantic=kb_corpus.SEMANTIC_QUERIES, top_k=TOP_K)
        table = kb_compare.format_table(report)
        print("\n" + table)

        keyword = report["keyword"]
        semantic = report["semantic"]
        self.assertEqual(keyword["hybrid"]["recall"], keyword["bm25"]["recall"],
                         f"混合模式不得让关键词查询的召回变差：{table}")
        self.assertGreaterEqual(semantic["vector"]["recall"], semantic["bm25"]["recall"],
                                f"向量检索应至少不弱于 BM25：{table}")
        self.assertGreaterEqual(semantic["hybrid"]["recall"], semantic["bm25"]["recall"],
                                f"混合检索应至少不弱于 BM25：{table}")


class TestCategoriesAndMigration(unittest.TestCase):
    """分类知识库：目录隔离、全局搜索、旧单库拆分。"""

    def test_project_key_is_filesystem_safe_and_stable(self) -> None:
        self.assertEqual(kb.safe_project_key("投后-意言科技"), "投后-意言科技")
        self.assertEqual(kb.safe_project_key("a/b:c*?"), "a_b_c__")
        self.assertEqual(kb.safe_project_key("   "), kb.UNCATEGORIZED)
        self.assertEqual(kb.safe_project_key("../etc"), "_etc")

    def test_same_name_escape_does_not_merge_two_categories(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="kb-cat-"))
        try:
            first = kb.ensure_project(tmp, "a/b")
            second = kb.ensure_project(tmp, "a:b")
            self.assertNotEqual(first, second)
            self.assertEqual(kb.project_name(first), "a/b")
            self.assertEqual(kb.project_name(second), "a:b")
            self.assertEqual(len(kb.list_projects(tmp)), 2)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_global_search_spans_categories_and_tags_results(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="kb-global-"))
        try:
            for name, text in (("甲库", "应收账款周转天数 92 天，回款明显变慢。"),
                               ("乙库", "应收账款周转天数 140 天，回款进一步放缓。")):
                dest = kb.ensure_project(tmp, name)
                (dest / kb.MATERIALS_DIRNAME / "m.md").write_text(text, encoding="utf-8")
                kb.index([str(dest / kb.MATERIALS_DIRNAME)], kb_dir=dest, vectors=False)
            everything = kb.search_scope("应收账款周转天数", tmp, top_k=10,
                                         retrieval="bm25")
            self.assertEqual({hit["project"] for hit in everything["hits"]}, {"甲库", "乙库"})
            self.assertEqual(everything["projects"], 2)
            only_one = kb.search_scope("应收账款周转天数", tmp, scope="乙库", top_k=10,
                                       retrieval="bm25")
            self.assertEqual({hit["project"] for hit in only_one["hits"]}, {"乙库"})
            missing = kb.search_scope("应收账款", tmp, scope="不存在", top_k=5)
            self.assertEqual(missing["hits"], [])
            self.assertTrue(any("分类" in w for w in missing["warnings"]))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_legacy_single_db_is_split_by_project(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="kb-legacy-"))
        try:
            root = tmp / "kb"
            materials = root / "materials"
            materials.mkdir(parents=True)
            (materials / "甲.md").write_text("甲公司 应收账款周转天数 92 天。", encoding="utf-8")
            (materials / "乙.md").write_text("乙公司 应收账款周转天数 140 天。", encoding="utf-8")
            # 重复上传留下的同内容副本：要保留文件，但不能在检索里变成两条一样的原文
            (materials / "甲 (2).md").write_text("甲公司 应收账款周转天数 92 天。", encoding="utf-8")
            con = sqlite3.connect(root / "index.db")
            con.executescript(kb.SCHEMA)
            con.execute("ALTER TABLE documents ADD COLUMN level TEXT")
            con.execute("ALTER TABLE documents ADD COLUMN project TEXT")
            for index, (name, project) in enumerate((("甲.md", "项目甲"), ("乙.md", "项目乙")), start=1):
                path = str((materials / name).resolve())
                con.execute(
                    "INSERT INTO documents(path,title,kind,hash,level,project,indexed_at)"
                    " VALUES(?,?,?,?,?,?,?)",
                    (path, name.rsplit(".", 1)[0], "md", f"h{index}", "internal",
                     project, "2026-01-01 00:00:00"))
                cur = con.execute(
                    "INSERT INTO chunks(doc_id,seq,section,kind,text,chunk_id) VALUES(?,?,?,?,?,?)",
                    (index, 0, "", "text", (materials / name).read_text(encoding="utf-8"),
                     kb._chunk_id("text", "", (materials / name).read_text(encoding="utf-8"))))
                con.execute("INSERT INTO fts(rowid,seg) VALUES(?,?)",
                            (int(cur.lastrowid), kb._seg_for_index((materials / name).read_text(encoding="utf-8"))))
            con.commit()
            con.close()

            outcome = kb.migrate_legacy(root)
            self.assertTrue(outcome["migrated"])
            self.assertEqual(set(outcome["projects"]), {"项目甲", "项目乙"})
            self.assertTrue(Path(outcome["backup"]).is_file(), "旧库必须留备份")
            self.assertFalse((root / "index.db").exists(), "旧库不能继续被当成主库")

            listed = {item["name"]: item for item in kb.list_projects(root)}
            self.assertEqual(set(listed), {"项目甲", "项目乙"})
            for name, filename in (("项目甲", "甲.md"), ("项目乙", "乙.md")):
                dest = Path(listed[name]["dir"])
                self.assertTrue((dest / "materials" / filename).is_file(),
                                "原始文件要搬进所属分类的 materials/")
            self.assertEqual(listed["项目甲"]["documents"], 1,
                             "内容完全相同的副本不应重复入库")
            self.assertEqual(len(list((Path(listed["项目甲"]["dir"]) / "materials").glob("*.md"))), 2)
            left = kb.search_scope("应收账款周转天数", root, scope="项目甲",
                                   top_k=5, retrieval="bm25")
            self.assertEqual({Path(hit["path"]).name for hit in left["hits"]}, {"甲.md"})
            global_hits = kb.search_scope("应收账款周转天数", root, top_k=10, retrieval="bm25")
            self.assertEqual({hit["project"] for hit in global_hits["hits"]},
                             {"项目甲", "项目乙"})
            self.assertFalse(kb.migrate_legacy(root)["migrated"], "迁移必须幂等")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":  # pragma: no cover
    unittest.main(verbosity=2)
