"""Structured table persistence tests."""

from __future__ import annotations

import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path

from comps_agent import kb
from tests.test_kb_xlsx import _financial_xlsx_fixture, _xlsx_fixture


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

    def test_report_metadata_is_persisted(self) -> None:
        path = self.tmp / "资产负债表.xlsx"
        path.write_bytes(_financial_xlsx_fixture(
            "2025年6月30日", "115,698,755.64", "79,191,670.70"))

        kb.store_structured_tables(
            self.con, self.doc_id, path, path.read_bytes())

        report_type, period = self.con.execute(
            "SELECT report_type,period FROM table_sources").fetchone()
        self.assertEqual(report_type, "资产负债表")
        self.assertEqual(period, "2025-06-30")

    def test_catalog_and_preview_read_persisted_rows(self) -> None:
        path = self.tmp / "资产负债表.xlsx"
        path.write_bytes(_financial_xlsx_fixture(
            "2025年6月30日", "115,698,755.64", "79,191,670.70"))
        kb.store_structured_tables(
            self.con, self.doc_id, path, path.read_bytes())
        self.con.commit()

        catalog = kb.structured_table_catalog(self.tmp / "kb")
        self.assertEqual(catalog["count"], 1)
        table = catalog["tables"][0]
        self.assertEqual(table["report_type"], "资产负债表")
        self.assertEqual(table["period"], "2025-06-30")
        self.assertEqual(table["row_count"], 2)
        self.assertEqual(table["column_count"], 4)
        self.assertEqual(
            [column["display_name"] for column in table["columns"]],
            ["项目", "行次", "期末余额", "期初余额"],
        )

        preview = kb.structured_table_preview(
            self.tmp / "kb", project=table["project"], table_id=table["id"], limit=1)
        self.assertEqual(preview["row_count"], 2)
        self.assertEqual(len(preview["rows"]), 1)
        self.assertTrue(preview["has_more"])
        self.assertEqual(
            preview["rows"][0]["values"]["项目"], "货币资金")
        self.assertEqual(
            preview["rows"][0]["values"]["期末余额"], "115,698,755.64")
        next_page = kb.structured_table_preview(
            self.tmp / "kb", project=table["project"], table_id=table["id"],
            limit=1, offset=1)
        self.assertFalse(next_page["has_more"])
        self.assertEqual(next_page["rows"][0]["values"]["项目"], "应收账款")

    def test_parallel_header_suffixes_have_readable_panel_labels(self) -> None:
        columns = kb._table_display_columns([  # noqa: SLF001
            {"name": "项目"}, {"name": "期末余额"},
            {"name": "项目_2"}, {"name": "期末余额_2"},
        ])

        self.assertEqual(
            [column["display_name"] for column in columns],
            ["项目（第1栏）", "期末余额（第1栏）",
             "项目（第2栏）", "期末余额（第2栏）"],
        )

    def test_old_table_sources_schema_is_migrated(self) -> None:
        db_dir = self.tmp / "old-kb"
        db_dir.mkdir()
        con = sqlite3.connect(db_dir / "index.db")
        con.execute(
            "CREATE TABLE table_sources("
            "id INTEGER PRIMARY KEY,doc_id INTEGER NOT NULL,table_key TEXT NOT NULL,"
            "title TEXT NOT NULL,sheet_name TEXT NOT NULL,header_row INTEGER,"
            "record_count INTEGER NOT NULL,fingerprint TEXT NOT NULL,created_at TEXT NOT NULL)"
        )
        con.commit()
        con.close()

        migrated = kb._connect(db_dir)  # noqa: SLF001
        try:
            columns = {
                row[1] for row in migrated.execute("PRAGMA table_info(table_sources)")
            }
        finally:
            migrated.close()
        self.assertIn("report_type", columns)
        self.assertIn("period", columns)


if __name__ == "__main__":
    unittest.main()
