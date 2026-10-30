"""Structured table query planning and execution tests."""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from comps_agent import kb
from comps_agent.table_query import resolve_column
from tests.test_kb_xlsx import _xlsx_fixture


class TestFieldResolution(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="table-query-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.path = self.tmp / "projects.xlsx"
        self.path.write_bytes(_xlsx_fixture())
        self.con = kb._connect(self.tmp / "kb")  # noqa: SLF001
        doc_id = self.con.execute(
            "INSERT INTO documents(path,title,kind,size,mtime,hash,owner,note,"
            "indexed_at,parser) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (str(self.path), self.path.stem, "xlsx", self.path.stat().st_size,
             self.path.stat().st_mtime, "test-hash", "", "", "now", "test"),
        ).lastrowid
        kb.store_structured_tables(
            self.con, doc_id, self.path, self.path.read_bytes())
        self.source_id = self.con.execute(
            "SELECT id FROM table_sources LIMIT 1").fetchone()[0]

    def tearDown(self) -> None:
        self.con.close()

    def test_resolves_generic_field_aliases(self) -> None:
        refs = resolve_column(self.con, "投资额", [self.source_id])
        self.assertTrue(refs)
        self.assertEqual(refs[0].name, "投资金额（万元）")
        self.assertTrue(resolve_column(self.con, "内部收益率", [self.source_id]))
        self.assertFalse(resolve_column(self.con, "不存在的字段", [self.source_id]))


if __name__ == "__main__":
    unittest.main()
