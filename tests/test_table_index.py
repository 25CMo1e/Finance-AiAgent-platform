"""Structured Excel/CSV extraction tests."""

from __future__ import annotations

import io
import tempfile
import unittest
import zipfile
from pathlib import Path

from comps_agent.table_index import extract_tables
from tests.test_kb_xlsx import _financial_xlsx_fixture, _xlsx_fixture


def _docx_financial_fixture() -> bytes:
    def paragraph(text: str) -> str:
        return f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>"

    def row(values: list[str]) -> str:
        return "<w:tr>" + "".join(
            f"<w:tc>{paragraph(value)}</w:tc>" for value in values
        ) + "</w:tr>"

    balance = "<w:tbl>" + "".join([
        row(["目 项", "行次", "期末余额", "期初余额",
             "项 目", "行次", "期末余额", "期初余额"]),
        row(["货币资金", "1", "100", "90", "短期借款", "32", "20", "10"]),
    ]) + "</w:tbl>"
    income = "<w:tbl>" + "".join([
        row(["项 目", "行次", "本期金额", "本年累计"]),
        row(["一、营业收入", "1", "30", "300"]),
    ]) + "</w:tbl>"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        zf.writestr(
            "word/document.xml",
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            "<w:body>" + paragraph("资产负债表 2024年12月31日") + balance
            + paragraph("利润表 2024年12月") + income + "</w:body></w:document>",
        )
    return buffer.getvalue()


def _pptx_table_fixture() -> bytes:
    rows = [
        ("重要科目", "2025年中报", "2024年"),
        ("应收账款", "7,774.61", "7,145.36"),
        ("存货", "1,235.68", "1,321.84"),
        ("应收账款周转率", "1.16", "1.55"),
        ("存货周转率", "4.76", "5.39"),
    ]

    def text_cell(value: str) -> str:
        return (
            "<a:tc><a:txBody><a:bodyPr/><a:lstStyle/>"
            f"<a:p><a:r><a:t>{value}</a:t></a:r></a:p>"
            "</a:txBody></a:tc>"
        )

    table = "<a:tbl>" + "".join(
        "<a:tr>" + "".join(text_cell(value) for value in row) + "</a:tr>"
        for row in rows
    ) + "</a:tbl>"
    slide = (
        '<p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
        f"<p:cSld><p:spTree><p:graphicFrame>{table}"
        "</p:graphicFrame></p:spTree></p:cSld></p:sld>"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        zf.writestr("ppt/slides/slide1.xml", slide)
    return buffer.getvalue()


def _docx_shareholder_fixture() -> bytes:
    def paragraph(value: str) -> str:
        return f"<w:p><w:r><w:t>{value}</w:t></w:r></w:p>"

    def row(values: list[str]) -> str:
        return "<w:tr>" + "".join(
            f"<w:tc>{paragraph(value)}</w:tc>" for value in values
        ) + "</w:tr>"

    rows = [
        ["序号", "股东姓名/名称", "注册资本(万元)", "持股比例"],
        ["1", "行稳二号", "17.3997", "1.8149%"],
        ["2", "爱杭煜达", "20.9582", "2.1861%"],
        ["3", "半导体装备基金", "30.9932", "3.2328%"],
        ["合计", "958.7232", "100%", ""],
    ]
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        zf.writestr(
            "word/document.xml",
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            "<w:body>" + paragraph("注册资本 2022年4月7日")
            + "<w:tbl>" + "".join(row(values) for values in rows)
            + "</w:tbl></w:body></w:document>",
        )
    return buffer.getvalue()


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

    def test_workbook_sheet_name_is_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "合并资产负债表.xlsx"
            path.write_bytes(_financial_xlsx_fixture(
                "2025年6月30日", "115,698,755.64", "79,191,670.70"))
            tables = extract_tables(path)

        self.assertEqual(tables[0].sheet_name, "资产负债表-合并")

    def test_docx_tables_keep_report_metadata_and_split_headers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "合并报表-aa有限公司202412盖章.docx"
            path.write_bytes(_docx_financial_fixture())
            tables = extract_tables(path)

        self.assertEqual([table.report_type for table in tables], ["资产负债表", "利润表"])
        self.assertEqual([table.period for table in tables], ["2024-12-31", "2024-12-31"])
        balance = tables[0]
        self.assertEqual(balance.columns[0].name, "项目")
        self.assertEqual(balance.columns[4].name, "项目_2")
        record = balance.records[0]
        self.assertEqual(record.display["期末余额"], "100")
        self.assertEqual(record.display["项目_2"], "短期借款")
        self.assertEqual(record.display["期末余额_2"], "20")

    def test_pptx_tables_preserve_rows_and_period_headers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "财务摘要.pptx"
            path.write_bytes(_pptx_table_fixture())
            tables = extract_tables(path)

        self.assertEqual(len(tables), 1)
        table = tables[0]
        self.assertEqual(
            [column.name for column in table.columns],
            ["重要科目", "2025年中报", "2024年"],
        )
        inventory = next(
            record for record in table.records
            if record.display["重要科目"] == "存货"
        )
        self.assertEqual(inventory.display["2025年中报"], "1,235.68")
        self.assertEqual(inventory.display["2024年"], "1,321.84")


if __name__ == "__main__":
    unittest.main()
