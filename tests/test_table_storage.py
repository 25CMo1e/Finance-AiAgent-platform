"""Structured table persistence tests."""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from comps_agent import kb
from tests.test_kb_xlsx import _xlsx_fixture


class TestStructuredStorage(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="table-storage-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.path = self.tmp / "projects.xlsx"
        self.path.write_bytes(_xlsx_fixture())
        self.con = kb._connect(self.tmp / "kb")  # noqa: SLF001
        self.doc_id = self.con.execute(
            "INSERT INTO documents(path,title,kind,size,mtime,hash,owner,note,"
            "indexed_at,parser) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (str(self.path), self.path.stem, "xlsx", self.path.stat().st_size,
             self.path.stat().st_mtime, "test-hash", "", "", "now", "test"),
        ).lastrowid

    def tearDown(self) -> None:
        self.con.close()

    def test_replace_is_idempotent_and_indexes_values(self) -> None:
        first = kb.store_structured_tables(
            self.con, self.doc_id, self.path, self.path.read_bytes())
        second = kb.store_structured_tables(
            self.con, self.doc_id, self.path, self.path.read_bytes())
        self.assertEqual(first["tables"], 1)
        self.assertEqual(first["records"], 40)
        self.assertEqual(second["records"], 40)
        row = self.con.execute(
            "SELECT tv.text_norm FROM table_values tv "
            "JOIN table_columns tc ON tc.id=tv.column_id "
            "WHERE tc.normalized_name='项目名称' AND tv.text_norm='26'"
        ).fetchone()
        self.assertEqual(row[0], "26")

    def test_delete_document_removes_all_table_rows(self) -> None:
        kb.store_structured_tables(
            self.con, self.doc_id, self.path, self.path.read_bytes())
        kb.delete_structured_doc(self.con, self.doc_id)
        for table in ("table_sources", "table_columns", "table_records", "table_values"):
            count = self.con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            self.assertEqual(count, 0, table)


if __name__ == "__main__":
    unittest.main()
