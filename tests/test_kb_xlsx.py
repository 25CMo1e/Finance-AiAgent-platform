"""Excel 数据表入库：表头识别、日期格式与按记录召回。"""

from __future__ import annotations

import io
import shutil
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from comps_agent import kb, kb_qa, llm


def _sheet_cell(ref: str, value: str | int, *, style: int | None = None,
                shared: bool = False, inline: bool = False) -> str:
    attrs = f' r="{ref}"'
    if style is not None:
        attrs += f' s="{style}"'
    if shared:
        attrs += ' t="s"'
        return f"<c{attrs}><v>{value}</v></c>"
    if inline:
        return f'<c{attrs} t="inlineStr"><is><t>{value}</t></is></c>'
    return f"<c{attrs}><v>{value}</v></c>"


def _xlsx_fixture() -> bytes:
    shared = [
        "注：以下项目为直投+管理类基金穿透投放项目",
        "序号", "项目名称", "投资时间", "投资金额（万元）", "行业",
        "领投", "大比例持股（5%以上）", "已退出金额", "退出时间",
        "目前余额", "收益情况(万元）", "减值计提情况", "年化收益率（单利）",
        "IRR", "绝对收益率",
    ]
    note = _sheet_cell("A2", 0, shared=True)
    note_row = f'<row r="2">{note}{_sheet_cell("D2", 46317, style=2)}</row>'
    header_row = (
        '<row r="3">'
        + _sheet_cell("A3", 1, shared=True)
        + _sheet_cell("B3", 2, shared=True)
        + _sheet_cell("C3", 3, shared=True)
        + _sheet_cell("D3", 4, shared=True)
        + _sheet_cell("E3", 5, shared=True)
        + _sheet_cell("F3", 6, shared=True)
        + _sheet_cell("G3", 7, shared=True)
        + _sheet_cell("H3", 8, shared=True)
        + _sheet_cell("I3", 9, shared=True)
        + _sheet_cell("J3", 10, shared=True)
        + _sheet_cell("K3", 11, shared=True)
        + _sheet_cell("L3", 12, shared=True)
        + _sheet_cell("M3", 13, shared=True)
        + _sheet_cell("N3", 14, shared=True)
        + _sheet_cell("O3", 15, shared=True)
        + "</row>"
    )
    rows = []
    for serial in range(1, 41):
        row_number = serial + 2
        if serial == 26:
            industry = "汽车智能"
        elif serial >= 31:
            industry = "信息技术"
        else:
            industry = "半导体设备"
        amount = 500 if serial == 26 else 1000
        date_serial = 44707 if serial == 26 else 44562
        if serial == 35:
            date_cell = _sheet_cell(f"C{row_number}", "2026-04-23", inline=True)
        elif serial == 36:
            date_cell = _sheet_cell(f"C{row_number}", "2026-06-11", inline=True)
        elif serial == 37:
            date_cell = _sheet_cell(
                f"C{row_number}", "2026/7/14 2026/7/16", inline=True)
        else:
            date_cell = _sheet_cell(f"C{row_number}", date_serial, style=2)
        extra = ""
        if serial == 26:
            extra = (
                _sheet_cell(f"F{row_number}", 500)
                + f'<c r="G{row_number}" s="0"/>'
                + _sheet_cell(f"H{row_number}", 0)
                + _sheet_cell(f"I{row_number}", 44708, style=2)
                + _sheet_cell(f"J{row_number}", "19904.900000000001", style=3)
                + _sheet_cell(f"K{row_number}", "1700.645025", style=3)
                + f'<c r="L{row_number}" s="0"/>'
                + f'<c r="M{row_number}" s="0"/>'
                + _sheet_cell(f"N{row_number}", "0.131149342660799", style=4)
                + _sheet_cell(f"O{row_number}", "8.5438511371571796E-2", style=4)
            )
        rows.append(
            f'<row r="{row_number}">'
            + _sheet_cell(f"A{row_number}", serial)
            + _sheet_cell(f"B{row_number}", serial, inline=True)
            + date_cell
            + _sheet_cell(f"D{row_number}", amount)
            + _sheet_cell(f"E{row_number}", industry, inline=True)
            + extra
            + "</row>"
        )

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        zf.writestr(
            "xl/sharedStrings.xml",
            '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            + "".join(f"<si><t>{value}</t></si>" for value in shared)
            + "</sst>",
        )
        zf.writestr(
            "xl/styles.xml",
            '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<numFmts count="2">'
            '<numFmt numFmtId="164" formatCode="yyyy/m/d"/>'
            '<numFmt numFmtId="165" formatCode="_ * #,##0.00_ ;_ * -#,##0.00_ "/>'
            '</numFmts>'
            '<cellXfs count="5">'
            '<xf numFmtId="0"/><xf numFmtId="0"/>'
            '<xf numFmtId="164" applyNumberFormat="1"/>'
            '<xf numFmtId="165" applyNumberFormat="1"/>'
            '<xf numFmtId="10" applyNumberFormat="1"/>'
            "</cellXfs></styleSheet>",
        )
        zf.writestr(
            "xl/worksheets/sheet1.xml",
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f"<sheetData>{note_row}{header_row}{''.join(rows)}</sheetData></worksheet>",
        )
    return buffer.getvalue()


def _docx_table_fixture() -> bytes:
    cells = ["项目名称", "行业", "投资金额（万元）", "噪声项目", "信息技术", "999"]
    row_xml = "".join(
        f"<w:tc><w:p><w:r><w:t>{cell}</w:t></w:r></w:p></w:tc>"
        for cell in cells
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        zf.writestr(
            "word/document.xml",
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            f"<w:body><w:tbl><w:tr>{row_xml}</w:tr></w:tbl></w:body></w:document>",
        )
    return buffer.getvalue()


class TestXlsxRecords(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="kb-xlsx-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.path = self.tmp / "数据总表.xlsx"
        self.path.write_bytes(_xlsx_fixture())

    def test_row_uses_real_header_and_formatted_date(self) -> None:
        chunks, note = kb.chunks_of(self.path)
        self.assertEqual(note, "")
        text = "\n".join(chunk.text for chunk in chunks)
        self.assertIn(
            "序号=26 | 项目名称=26 | 投资时间=2022-05-26"
            " | 投资金额（万元）=500 | 行业=汽车智能",
            text,
        )
        self.assertNotIn("46317=项目名称", text)
        self.assertNotIn("投资时间=44707", text)

    def test_blank_cells_do_not_shift_later_columns(self) -> None:
        chunks, _note = kb.chunks_of(self.path)
        text = "\n".join(chunk.text for chunk in chunks if "序号=26 " in chunk.text)
        self.assertIn(
            "领投=500 | 已退出金额=0 | 退出时间=2022-05-27",
            text,
        )

    def test_number_formats_match_excel_display(self) -> None:
        chunks, _note = kb.chunks_of(self.path)
        text = "\n".join(chunk.text for chunk in chunks if "序号=26 " in chunk.text)
        self.assertIn(
            "目前余额=19,904.90 | 收益情况(万元）=1,700.65"
            " | IRR=13.11% | 绝对收益率=8.54%",
            text,
        )

    def test_year_aggregate_returns_every_matching_record(self) -> None:
        root = self.tmp / "kb-aggregate"
        project = kb.ensure_project(root, "数据总表")
        kb.index([str(self.path)], kb_dir=project, vectors=False)
        result = kb.search_scope(
            "2026年的投资项目有哪些",
            kb_root=root,
            scope="数据总表",
            retrieval="hybrid",
        )
        self.assertIn("aggregate", result)
        self.assertEqual(result["aggregate"]["count"], 3)
        names = {
            kb._field_value(hit["text"], "项目名称")  # noqa: SLF001
            for hit in result["hits"]
        }
        self.assertEqual(names, {"35", "36", "37"})

    def test_year_aggregate_query_variants(self) -> None:
        queries = {
            "2026年的投资项目": ["项目名称", "投资时间"],
            "2026年投资项目": ["项目名称", "投资时间"],
            "2026年投资了哪些项目": ["项目名称", "投资时间"],
            "2026年投了哪些项目": ["项目名称", "投资时间"],
            "哪些项目是2026年投资的": ["项目名称", "投资时间"],
            "列出2026年投资的项目": ["项目名称", "投资时间"],
            "请从投资时间里找到2026年投资的项目，并列示出名称和金额":
                ["项目名称", "投资时间", "投资金额（万元）"],
        }
        for query, fields in queries.items():
            with self.subTest(query=query):
                self.assertEqual(
                    kb._query_aggregate(query),  # noqa: SLF001
                    {"field": "投资时间", "year": "2026", "op": "year",
                     "fields": fields},
                )

    def test_aggregate_answer_includes_requested_amount(self) -> None:
        root = self.tmp / "kb-aggregate-fields"
        project = kb.ensure_project(root, "数据总表")
        kb.index([str(self.path)], kb_dir=project, vectors=False)
        with mock.patch.object(
                llm, "answer_from_context", return_value="只找到三个项目 [1]。"):
            outcome = kb_qa.ask(
                "请从投资时间里找到2026年投资的项目，并列示出名称和金额",
                kb_dir=root,
                scope="数据总表",
                use_llm=True,
            )
        self.assertEqual(outcome["answer_source"], "exact")
        self.assertIn("共 3 个", outcome["answer"])
        self.assertIn("项目名称：35；投资时间：2026-04-23；投资金额（万元）：1000",
                      outcome["answer"])

    def test_industry_aggregate_returns_all_names_and_amounts(self) -> None:
        root = self.tmp / "kb-aggregate-industry"
        project = kb.ensure_project(root, "数据总表")
        kb.index([str(self.path)], kb_dir=project, vectors=False)
        with mock.patch.object(
                llm, "answer_from_context", return_value="只找到两个项目 [1][2]。"):
            outcome = kb_qa.ask(
                "找到信息技术项目，并列示出名称和金额",
                kb_dir=root,
                scope="数据总表",
                use_llm=True,
            )
        self.assertEqual(outcome["answer_source"], "exact")
        self.assertEqual(outcome["aggregate"]["count"], 10)
        self.assertEqual(outcome["aggregate"]["field"], "行业")
        self.assertEqual(outcome["aggregate"]["value"], "信息技术")
        for serial in range(31, 41):
            self.assertIn(f"项目名称：{serial}；", outcome["answer"])
        self.assertIn("投资金额（万元）：1000", outcome["answer"])

    def test_global_industry_aggregate_prefers_spreadsheet_records(self) -> None:
        root = self.tmp / "kb-aggregate-industry-global"
        table_project = kb.ensure_project(root, "数据总表")
        other_project = kb.ensure_project(root, "其他资料")
        table_copy = table_project / kb.MATERIALS_DIRNAME / self.path.name
        noise = other_project / kb.MATERIALS_DIRNAME / "噪声.docx"
        table_copy.write_bytes(self.path.read_bytes())
        noise.write_bytes(_docx_table_fixture())
        kb.index([str(table_copy)], kb_dir=table_project, vectors=False)
        kb.index([str(noise)], kb_dir=other_project, vectors=False)

        outcome = kb_qa.ask(
            "找到信息技术项目，并列示出名称和金额",
            kb_dir=root,
            scope="",
            use_llm=False,
        )
        self.assertEqual(outcome["answer_source"], "exact")
        self.assertEqual(outcome["aggregate"]["count"], 10)
        self.assertNotIn("噪声项目", outcome["answer"])

    def test_index_writes_structured_rows_and_replaces_on_update(self) -> None:
        root = self.tmp / "kb-structured-index"
        project = kb.ensure_project(root, "数据总表")
        before = kb.index([str(self.path)], kb_dir=project, vectors=False)
        self.assertEqual(before["structured_tables"], 1)
        self.assertEqual(before["structured_records"], 40)
        second = kb.index([str(self.path)], kb_dir=project, vectors=False)
        self.assertEqual(second["structured_records"], 0)
        con = kb._connect(project)  # noqa: SLF001
        try:
            records = con.execute("SELECT COUNT(*) FROM table_records").fetchone()[0]
        finally:
            con.close()
        self.assertEqual(records, 40)

    def test_structured_route_wins_before_rag(self) -> None:
        root = self.tmp / "kb-structured-route"
        project = kb.ensure_project(root, "数据总表")
        kb.index([str(self.path)], kb_dir=project, vectors=False)
        result = kb.search_scope(
            "找到信息技术项目，并列示出名称和金额",
            kb_root=root,
            scope="数据总表",
        )
        self.assertEqual(result["query_mode"], "structured")
        self.assertEqual(result["aggregate"]["count"], 10)
        self.assertEqual(result["hits"][0]["kind"], "structured")

    def test_free_text_question_still_uses_rag(self) -> None:
        root = self.tmp / "kb-structured-fallback"
        project = kb.ensure_project(root, "数据总表")
        kb.index([str(self.path)], kb_dir=project, vectors=False)
        result = kb.search_scope(
            "这个项目为什么延期退出",
            kb_root=root,
            scope="数据总表",
        )
        self.assertNotEqual(result["query_mode"], "structured")
        self.assertIn("hits", result)

    def test_global_structured_results_deduplicate_records(self) -> None:
        root = self.tmp / "kb-structured-global"
        first = kb.ensure_project(root, "数据总表")
        second = kb.ensure_project(root, "另一分类")
        first_copy = first / kb.MATERIALS_DIRNAME / self.path.name
        second_copy = second / kb.MATERIALS_DIRNAME / self.path.name
        first_copy.write_bytes(self.path.read_bytes())
        second_copy.write_bytes(self.path.read_bytes())
        kb.index([str(first_copy)], kb_dir=first, vectors=False)
        kb.index([str(second_copy)], kb_dir=second, vectors=False)
        result = kb.search_scope(
            "找到信息技术项目，并列示出名称和金额",
            kb_root=root,
            scope="",
        )
        self.assertEqual(result["aggregate"]["count"], 10)

    def test_structured_question_contracts(self) -> None:
        root = self.tmp / "kb-structured-contracts"
        project = kb.ensure_project(root, "数据总表")
        kb.index([str(self.path)], kb_dir=project, vectors=False)
        cases = [
            ("2026年的投资项目有哪些", 3),
            ("找到信息技术项目，并列示出名称和金额", 10),
            ("项目名称为9的信息", 1),
        ]
        for question, expected in cases:
            with self.subTest(question=question):
                result = kb_qa.ask(
                    question,
                    kb_dir=root,
                    scope="数据总表",
                    use_llm=False,
                )
                self.assertEqual(result["answer_source"], "exact")
                self.assertEqual(result["query_mode"], "structured")
                self.assertEqual(result["aggregate"]["count"], expected)

    def test_year_aggregate_answer_is_deterministic_without_model(self) -> None:
        root = self.tmp / "kb-aggregate-qa"
        project = kb.ensure_project(root, "数据总表")
        kb.index([str(self.path)], kb_dir=project, vectors=False)
        with mock.patch.object(
                llm, "answer_from_context", return_value="只找到项目35 [1]。") as call:
            outcome = kb_qa.ask(
                "2026年的投资项目有哪些",
                kb_dir=root,
                scope="数据总表",
                use_llm=True,
            )
        self.assertEqual(outcome["answer_source"], "exact")
        self.assertIn("共 3 个", outcome["answer"])
        self.assertIn("项目名称：35", outcome["answer"])
        self.assertIn("项目名称：36", outcome["answer"])
        self.assertIn("项目名称：37", outcome["answer"])
        call.assert_not_called()

    def test_year_aggregate_without_matches_returns_zero(self) -> None:
        root = self.tmp / "kb-aggregate-empty"
        project = kb.ensure_project(root, "数据总表")
        kb.index([str(self.path)], kb_dir=project, vectors=False)
        result = kb.search_scope(
            "2030年的投资项目有哪些",
            kb_root=root,
            scope="数据总表",
            retrieval="hybrid",
        )
        self.assertEqual(result["aggregate"]["count"], 0)
        self.assertEqual(result["hits"], [])
        outcome = kb_qa.ask(
            "2030年的投资项目有哪些",
            kb_dir=root,
            scope="数据总表",
            use_llm=True,
        )
        self.assertEqual(outcome["answer_source"], "exact")
        self.assertIn("共 0 个", outcome["answer"])

    def test_global_aggregate_counts_duplicate_file_once(self) -> None:
        root = self.tmp / "kb-aggregate-global"
        first = kb.ensure_project(root, "数据总表")
        second = kb.ensure_project(root, "未分类")
        first_copy = first / kb.MATERIALS_DIRNAME / self.path.name
        second_copy = second / kb.MATERIALS_DIRNAME / self.path.name
        first_copy.write_bytes(self.path.read_bytes())
        second_copy.write_bytes(self.path.read_bytes())
        kb.index([str(first_copy)], kb_dir=first, vectors=False)
        kb.index([str(second_copy)], kb_dir=second, vectors=False)

        result = kb.search_scope(
            "2026年的投资项目有哪些",
            kb_root=root,
            scope="",
            retrieval="hybrid",
        )
        self.assertEqual(result["aggregate"]["count"], 3)
        self.assertEqual(len(result["hits"]), 3)
        self.assertEqual(
            {kb._field_value(hit["text"], "项目名称") for hit in result["hits"]},  # noqa: SLF001
            {"35", "36", "37"},
        )

    def test_lookup_value_stops_before_requested_field(self) -> None:
        cases = {
            "项目名称为26的投资时间是什么时候": [("项目名称", "26")],
            "项目名称为22的，在什么行业，退出了吗，收益情况呢": [("项目名称", "22")],
            "项目名称为9，退出了吗": [("项目名称", "9")],
            "序号35的收益情况": [("序号", "35")],
        }
        for query, expected in cases.items():
            with self.subTest(query=query):
                self.assertEqual(kb._query_lookups(query), expected)  # noqa: SLF001

    def test_each_table_record_is_retrievable_within_qa_context(self) -> None:
        root = self.tmp / "kb"
        project = kb.ensure_project(root, "数据总表")
        kb.index([str(self.path)], kb_dir=project, vectors=False)
        with mock.patch.object(llm, "answer_from_context") as call:
            outcome = kb_qa.ask(
                "项目名称为26的投资时间是什么时候？",
                kb_dir=root,
                scope="数据总表",
                retrieval="bm25",
                use_llm=True,
            )

        self.assertEqual(outcome["answer_source"], "exact")
        self.assertIn("项目名称：26", outcome["answer"])
        self.assertIn("投资时间：2022-05-26", outcome["answer"])
        call.assert_not_called()

    def test_multiple_exact_project_questions_survive_hybrid_top_five(self) -> None:
        """多个项目、多种自然语言问法都要锁定精确记录，不能被向量挤出 Top-5。"""

        root = self.tmp / "kb-hybrid"
        project = kb.ensure_project(root, "数据总表")
        kb.index([str(self.path)], kb_dir=project, vectors=False)
        cases = {
            "项目名称为9的信息": "项目名称：9",
            "项目名称为22的，在什么行业，退出了吗，收益情况呢": "项目名称：22",
            "项目名称为26的投资时间是什么时候": "项目名称：26",
            "序号35的收益情况": "项目名称：35",
        }
        with mock.patch.object(llm, "answer_from_context") as call:
            for query, expected in cases.items():
                with self.subTest(query=query):
                    outcome = kb_qa.ask(
                        query,
                        kb_dir=root,
                        scope="数据总表",
                        retrieval="hybrid",
                        use_llm=True,
                    )
                    self.assertEqual(outcome["answer_source"], "exact")
                    self.assertTrue(outcome["citations"])
                    self.assertIn(expected, outcome["citations"][0]["text"])
            call.assert_not_called()


if __name__ == "__main__":
    unittest.main()
