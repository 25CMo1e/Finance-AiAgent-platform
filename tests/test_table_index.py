"""Structured Excel/CSV extraction tests."""

from __future__ import annotations

import io
import tempfile
import unittest
import zipfile
from pathlib import Path

from comps_agent.table_index import extract_tables
from tests.test_kb_xlsx import _xlsx_fixture


class TestStructuredTableExtraction(unittest.TestCase):
    def test_extracts_headers_types_display_and_row_numbers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "projects.xlsx"
            path.write_bytes(_xlsx_fixture())
            tables = extract_tables(path)

        self.assertEqual(len(tables), 1)
        table = tables[0]
        self.assertEqual(table.sheet_name, "sheet1")
        row = next(item for item in table.records
                   if item.display.get("项目名称") == "26")
        self.assertEqual(row.row_number, 28)
        self.assertEqual(row.display["投资时间"], "2022-05-26")
        self.assertEqual(row.display["目前余额"], "19,904.90")
        self.assertEqual(row.display["IRR"], "13.11%")
        self.assertEqual(row.values["IRR"].data_type, "percent")
        self.assertAlmostEqual(row.values["IRR"].number, 0.131149342660799)

    def test_csv_uses_one_table_and_preserves_row_numbers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "projects.csv"
            path.write_text(
                "项目名称,行业,投资金额（万元）\n"
                "甲,半导体材料,1200\n",
                encoding="utf-8",
            )
            tables = extract_tables(path)

        self.assertEqual(len(tables), 1)
        self.assertEqual(tables[0].records[0].row_number, 2)
        self.assertEqual(tables[0].records[0].display["项目名称"], "甲")
        self.assertEqual(tables[0].records[0].values["投资金额（万元）"].number, 1200.0)


if __name__ == "__main__":
    unittest.main()
