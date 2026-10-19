"""文件脱敏页：版式还原、脱敏规则、.docx 产出的回归测试。

测试自己现场造一份 PDF（手写 content stream，零依赖、几何完全可控），这样断言能
直接盯住「坐标 → 版式」的换算：居中标题、正文分段、表格边框线、字号、页边距。
没装 pdfminer 的环境会自动跳过跟 PDF 坐标相关的用例（其余照常跑）。
"""

from __future__ import annotations

import io
import tempfile
import unittest
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from unittest import mock

from comps_agent import desens, page_layout as pl


# --------------------------------------------------------------------------- #
# 现场造 PDF：页宽高、文字坐标、表格线全部自己定
# --------------------------------------------------------------------------- #


def _build_pdf(content: str, width: int = 595, height: int = 842) -> bytes:
    """把 content stream 包成一份最小可用的单页 PDF。"""

    stream = content.encode("latin-1")
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {width} {height}] "
         "/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>"),
        f"<< /Length {len(stream)} >>\nstream\n{content}\nendstream",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = []
    for index, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{index} 0 obj\n{body}\nendobj\n".encode("latin-1")
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode("latin-1")
    out += b"0000000000 65535 f \n"
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode("latin-1")
    out += (f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref}\n%%EOF\n").encode("latin-1")
    return bytes(out)


SAMPLE_PDF = _build_pdf(
    "\n".join([
        "BT /F1 22 Tf 216 760 Td (Quarterly Report) Tj ET",
        "BT /F1 11 Tf 72 700 Td (This is the first body line of a paragraph) Tj ET",
        "BT /F1 11 Tf 72 686 Td (and this is its second line.) Tj ET",
        "BT /F1 11 Tf 108 640 Td (Indented sub point) Tj ET",
        # 表格：3 列 × 2 行，外框 + 内线（线宽 1pt）
        "1 w 0 0 0 RG",
        "72 560 m 420 560 l S",
        "72 530 m 420 530 l S",
        "72 500 m 420 500 l S",
        "72 500 m 72 560 l S",
        "188 500 m 188 560 l S",
        "304 500 m 304 560 l S",
        "420 500 m 420 560 l S",
        "BT /F1 10 Tf 76 542 Td (Metric) Tj ET",
        "BT /F1 10 Tf 192 542 Td (Value) Tj ET",
        "BT /F1 10 Tf 308 542 Td (Note) Tj ET",
        "BT /F1 10 Tf 76 512 Td (Revenue) Tj ET",
        "BT /F1 10 Tf 192 512 Td (3.9x) Tj ET",
        "BT /F1 10 Tf 308 512 Td (median 3.7x) Tj ET",
    ]))


class TestPdfLayout(unittest.TestCase):
    """数字版 PDF → 版面模型：坐标、字号、对齐、表格都要还原。"""

    @classmethod
    def setUpClass(cls) -> None:
        if not pl.pdfminer_available():
            raise unittest.SkipTest("未安装 pdfminer.six")

    def setUp(self) -> None:
        self.doc = pl.from_pdf("sample.pdf", SAMPLE_PDF)
        self.page = self.doc.pages[0]

    def test_page_geometry_follows_the_original(self) -> None:
        self.assertAlmostEqual(self.page.width, 595, delta=1)
        self.assertAlmostEqual(self.page.height, 842, delta=1)
        self.assertLess(self.page.margin_left, 80)          # 版心左边 = 正文最左
        self.assertGreater(self.page.margin_top, 40)

    def test_centered_title_is_recognised(self) -> None:
        first = self.page.items[0]
        self.assertIsInstance(first, pl.Para)
        self.assertEqual(first.kind, "heading")
        self.assertEqual(first.align, "center")
        self.assertAlmostEqual(first.size, 22, delta=1.5)

    def test_wrapped_lines_become_one_paragraph(self) -> None:
        texts = [item.text for item in self.page.items if isinstance(item, pl.Para)]
        joined = [t for t in texts if "first body line" in t]
        self.assertEqual(len(joined), 1)
        self.assertIn("second line", joined[0])             # 两行拼成一段
        self.assertNotIn("\n", joined[0])

    def test_indent_is_kept(self) -> None:
        indented = [item for item in self.page.items
                    if isinstance(item, pl.Para) and item.text.startswith("Indented")]
        self.assertEqual(len(indented), 1)
        self.assertGreater(indented[0].indent_left, 20)

    def test_ruled_box_becomes_a_table(self) -> None:
        tables = [item for item in self.page.items if isinstance(item, pl.Table)]
        self.assertEqual(len(tables), 1)
        table = tables[0]
        self.assertEqual(len(table.rows), 2)
        self.assertEqual(len(table.widths), 3)
        self.assertEqual(table.rows[0][0], "Metric")
        self.assertEqual(table.rows[1][1], "3.9x")

    def test_table_text_is_not_repeated_as_paragraphs(self) -> None:
        texts = [item.text for item in self.page.items if isinstance(item, pl.Para)]
        self.assertFalse([t for t in texts if "median 3.7x" in t])

    def test_scan_without_text_layer_falls_back(self) -> None:
        blank = _build_pdf("")                              # 没有文字层 = 扫描件
        doc = pl.from_pdf("blank.pdf", blank)
        self.assertEqual(doc.plain_text().strip(), "")
        self.assertEqual(doc.stats["chars"], 0)

    def test_unmapped_bullet_glyph_is_restored_and_disclosed(self) -> None:
        """没有 ToUnicode 映射的字形只还原最确定的一个，其余保持原样。"""

        text, hits = pl._fix_unmapped("(cid:127) 正文 (cid:999) 结尾")   # noqa: SLF001
        self.assertEqual(text, "• 正文 (cid:999) 结尾")
        self.assertEqual(hits, 1)


class TestMarkdownLayout(unittest.TestCase):
    """OCR 的结构化结果（Markdown + HTML 表格）→ 层级还原。"""

    def test_headings_paragraphs_and_pipe_table(self) -> None:
        doc = pl.from_markdown(
            "# 标题一\n\n正文一段。\n继续这一行。\n\n## 小标题\n\n"
            "| 指标 | 数值 |\n| --- | --- |\n| 营收 | 3.9x |\n")
        kinds = [getattr(item, "kind", "table") for item in doc.pages[0].items]
        self.assertEqual(kinds[0], "heading")
        self.assertIn("table", kinds)
        first = doc.pages[0].items[0]
        self.assertEqual(first.level, 1)
        self.assertGreater(first.size, doc.pages[0].items[1].size)
        para = doc.pages[0].items[1]
        self.assertIn("正文一段。继续这一行。", para.text)   # 中文换行不留空格
        table = [i for i in doc.pages[0].items if isinstance(i, pl.Table)][0]
        self.assertTrue(table.header)
        self.assertEqual(table.rows[0], ["指标", "数值"])

    def test_html_table_from_ocr_is_parsed(self) -> None:
        doc = pl.from_markdown(
            "说明文字。\n\n<table><tr><th>序号</th><th>企业名称</th></tr>"
            "<tr><td>1</td><td>三凯传动（南京）有限公司</td></tr></table>\n\n结尾。")
        tables = [i for i in doc.pages[0].items if isinstance(i, pl.Table)]
        self.assertEqual(len(tables), 1)
        self.assertEqual(tables[0].rows[1][1], "三凯传动（南京）有限公司")
        paragraphs = [i.text for i in doc.pages[0].items if isinstance(i, pl.Para)]
        self.assertIn("说明文字。", paragraphs)
        self.assertIn("结尾。", paragraphs)

    def test_ocr_engine_gets_the_no_coordinates_note(self) -> None:
        doc = pl.from_markdown("正文。", engine="ocr-markdown")
        self.assertTrue(any("没有坐标" in note for note in doc.notes))
        plain = pl.from_markdown("正文。", engine="text")
        self.assertFalse(any("OCR 结果只有结构" in note for note in plain.notes))


# --------------------------------------------------------------------------- #
# 脱敏规则
# --------------------------------------------------------------------------- #


def _doc_with(text: str) -> pl.LayoutDoc:
    return pl.from_markdown(text, name="t.md", engine="text")


class TestRedaction(unittest.TestCase):
    def test_token_style_replaces_hits_with_labels(self) -> None:
        doc = _doc_with("联系电话 13812345678，邮箱 zhangsan@example.com。")
        report = desens.redact(doc, ["phone", "email"], style="token")
        text = doc.pages[0].items[0].text
        self.assertIn("[手机号]", text)
        self.assertIn("[邮箱]", text)
        self.assertNotIn("13812345678", text)
        self.assertEqual(report["total"], 2)

    def test_partial_style_keeps_head_and_tail(self) -> None:
        doc = _doc_with("身份证 11010119900307123X，卡号 6222021234567890123。")
        desens.redact(doc, ["idcard", "bank"], style="partial")
        text = doc.pages[0].items[0].text
        self.assertIn("110101********123X", text)
        self.assertIn("6222***********0123", text)

    def test_overlapping_rules_do_not_double_mask(self) -> None:
        """18 位身份证也满足「16~19 位数字」的卡号规则，只能按身份证处理一次。"""

        doc = _doc_with("证件号 110101199003071234 备案。")
        report = desens.redact(doc, ["idcard", "bank"], style="token")
        self.assertEqual(report["total"], 1)
        self.assertEqual(report["rules"][0]["id"], "idcard")

    def test_custom_keywords_are_literal(self) -> None:
        doc = _doc_with("本次交易代号 星河计划，对方为星河科技。")
        report = desens.redact(doc, [], keywords=["星河计"], style="token")
        self.assertEqual(report["total"], 1)
        self.assertIn("[已脱敏]", doc.pages[0].items[0].text)

    def test_samples_never_leak_the_original_value(self) -> None:
        doc = _doc_with("电话 13812345678。")
        report = desens.redact(doc, ["phone"], style="token")
        self.assertNotIn("13812345678", str(report))

    def test_table_cells_are_redacted_too(self) -> None:
        doc = pl.from_markdown("| 联系人 | 电话 |\n| --- | --- |\n| 张三 | 13812345678 |")
        desens.redact(doc, ["phone"], style="token")
        table = [item for item in doc.pages[0].items if isinstance(item, pl.Table)][0]
        self.assertEqual(table.rows[1][1], "[手机号]")

    def test_no_rules_changes_nothing(self) -> None:
        doc = _doc_with("原文 13812345678 保持不动。")
        report = desens.redact(doc, [])
        self.assertFalse(report["enabled"])
        self.assertIn("13812345678", doc.pages[0].items[0].text)

    def test_masked_runs_are_recorded_for_highlighting(self) -> None:
        doc = _doc_with("电话 13812345678 备用。")
        desens.redact(doc, ["phone"], style="partial")
        para = doc.pages[0].items[0]
        self.assertEqual([masked for _text, masked in para.runs],
                         [False, True, False])
        self.assertIn("138****5678", para.text)


# --------------------------------------------------------------------------- #
# .docx 产出
# --------------------------------------------------------------------------- #


def _read_docx(path: Path) -> dict:
    with zipfile.ZipFile(path) as zf:
        return {name: zf.read(name) for name in zf.namelist()}


class TestDocxOutput(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.out = Path(self.tmp.name) / "out.docx"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _flow_doc(self) -> pl.LayoutDoc:
        doc = pl.from_markdown(
            "# 报告标题\n\n正文一段，含 <尖括号> 与 & 符号。\n\n"
            "| 指标 | 数值 |\n| --- | --- |\n| 营收 | 3.9x |\n")
        doc.pages[0].items.append(pl.Image(data=b"\x89PNG\r\n\x1a\n" + b"0" * 40,
                                           ext="png", width=200, height=100))
        return doc

    def test_parts_are_valid_and_complete(self) -> None:
        desens.write_docx(self._flow_doc(), self.out)
        parts = _read_docx(self.out)
        for name in ("[Content_Types].xml", "_rels/.rels", "word/document.xml",
                     "word/styles.xml", "word/_rels/document.xml.rels",
                     "word/media/image1.png", "docProps/core.xml"):
            self.assertIn(name, parts)
        for name in ("word/document.xml", "word/styles.xml",
                     "word/_rels/document.xml.rels", "[Content_Types].xml"):
            ET.fromstring(parts[name])                     # XML 必须能解析

    def test_text_table_and_image_all_carry_over(self) -> None:
        desens.write_docx(self._flow_doc(), self.out)
        body = _read_docx(self.out)["word/document.xml"].decode()
        self.assertIn("报告标题", body)
        self.assertIn("&lt;尖括号&gt; 与 &amp; 符号", body)   # 特殊字符被转义
        self.assertIn("<w:tbl>", body)
        self.assertIn("3.9x", body)
        self.assertIn("<w:drawing>", body)
        self.assertIn('r:embed="rId100"', body)

    def test_page_size_and_margins_come_from_the_original(self) -> None:
        page = pl.Page(width=595.3, height=841.9, margin_top=72, margin_bottom=72,
                       margin_left=57, margin_right=57.8)
        page.items.append(pl.Para(text="x"))
        desens.write_docx(pl.LayoutDoc(pages=[page]), self.out)
        body = _read_docx(self.out)["word/document.xml"].decode()
        self.assertIn('<w:pgSz w:w="11906" w:h="16838"/>', body)
        self.assertIn('w:left="1140"', body)               # 57pt = 1140 twips

    def test_one_section_per_original_page(self) -> None:
        pages = [pl.Page(items=[pl.Para(text=f"第 {i} 页")]) for i in range(1, 4)]
        desens.write_docx(pl.LayoutDoc(pages=pages), self.out)
        body = _read_docx(self.out)["word/document.xml"].decode()
        self.assertEqual(body.count("<w:sectPr>"), 3)
        self.assertIn('w:val="nextPage"', body)

    def test_absolute_mode_places_lines_and_tables(self) -> None:
        para = pl.Para(text="标题", size=16, lines=[pl.ParaLine(
            text="标题", x=120, y=300, width=80, size=16)])
        page = pl.Page(items=[para, pl.Table(rows=[["a"]], widths=[100],
                                             x=60, y=400)])
        desens.write_docx(pl.LayoutDoc(pages=[page]), self.out, mode="absolute")
        body = _read_docx(self.out)["word/document.xml"].decode()
        self.assertIn("<w:framePr", body)
        self.assertIn('w:x="2400" w:y="6000"', body)       # 120pt / 300pt → twips
        self.assertIn("<w:tblpPr", body)
        self.assertIn('w:tblpX="1200" w:tblpY="8000"', body)

    def test_absolute_request_degrades_without_coordinates(self) -> None:
        doc = pl.from_markdown("# 只有结构")
        desens.write_docx(doc, self.out, mode="absolute")
        body = _read_docx(self.out)["word/document.xml"].decode()
        self.assertNotIn("<w:framePr", body)
        self.assertIn("只有结构", body)

    def test_mask_highlight_is_opt_in(self) -> None:
        doc = _doc_with("电话 13812345678。")
        desens.redact(doc, ["phone"], style="partial")
        desens.write_docx(doc, self.out, mark_masks=True)
        self.assertIn('<w:highlight w:val="yellow"/>',
                      _read_docx(self.out)["word/document.xml"].decode())
        desens.write_docx(doc, self.out, mark_masks=False)
        self.assertNotIn("<w:highlight",
                         _read_docx(self.out)["word/document.xml"].decode())

    def test_headings_use_word_heading_styles(self) -> None:
        desens.write_docx(self._flow_doc(), self.out)
        body = _read_docx(self.out)["word/document.xml"].decode()
        self.assertIn('<w:pStyle w:val="Heading1"/>', body)
        self.assertIn('<w:outlineLvl w:val="0"/>', body)


# --------------------------------------------------------------------------- #
# 转换编排
# --------------------------------------------------------------------------- #


class TestConvert(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.out = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_pdf_goes_through_the_coordinate_path(self) -> None:
        if not pl.pdfminer_available():
            self.skipTest("未安装 pdfminer.six")
        result = desens.convert("sample.pdf", SAMPLE_PDF, self.out, mode="flow")
        self.assertEqual(result["engine"], "pdf-layout")
        self.assertTrue(result["by_coordinates"])
        self.assertEqual(result["mode"], "flow")
        self.assertTrue(Path(result["docx"]["path"]).is_file())
        self.assertIn("Quarterly Report", result["preview_html"])
        self.assertGreater(result["stats"]["tables"], 0)

    def test_redaction_is_applied_to_the_exported_text(self) -> None:
        if not pl.pdfminer_available():
            self.skipTest("未安装 pdfminer.six")
        result = desens.convert("sample.pdf", SAMPLE_PDF, self.out,
                                rule_ids=["amount"], keywords=["Revenue", "Indented"],
                                style="token", mark_masks=True)
        body = _read_docx(Path(result["docx"]["path"]))["word/document.xml"].decode()
        self.assertIn("[已脱敏]", body)
        self.assertIn('<mark class="mk">', result["preview_html"])
        self.assertEqual(result["redactions"]["total"], 2)

    def test_text_input_falls_back_to_structure(self) -> None:
        result = desens.convert("notes.txt", "第一段。\n\n第二段。".encode(), self.out)
        self.assertEqual(result["engine"], "text")
        self.assertFalse(result["by_coordinates"])

    def test_scan_without_ocr_gives_an_actionable_error(self) -> None:
        from comps_agent import ocr

        with mock.patch.object(ocr, "enabled", return_value=False):
            with self.assertRaises(desens.DesensError) as ctx:
                desens.convert("scan.png", b"\x89PNG\r\n\x1a\n" + b"0" * 32, self.out)
        self.assertIn("COMPS_OCR_URL", str(ctx.exception))

    def test_absolute_mode_is_downgraded_for_structured_only_sources(self) -> None:
        result = desens.convert("notes.txt", "只有文字。".encode(), self.out,
                                mode="absolute")
        self.assertEqual(result["mode"], "flow")
        self.assertTrue(any("流式排版" in note for note in result["notes"]))

    def test_options_expose_rules_and_modes(self) -> None:
        opts = desens.options()
        self.assertEqual([rule["id"] for rule in opts["rules"]],
                         ["phone", "idcard", "bank", "email", "uscc", "amount"])
        self.assertEqual([mode["id"] for mode in opts["modes"]], ["flow", "absolute"])
        self.assertIn("sample", opts["rules"][0])


if __name__ == "__main__":
    unittest.main()
