"""Broad file-format ingestion: images, legacy Office, containers and archives."""

from __future__ import annotations

import io
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from comps_agent import documents, kb, ocr


def _zip_bytes(members: dict[str, bytes | str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for name, value in members.items():
            zf.writestr(name, value)
    return buffer.getvalue()


class TestDocumentFormats(unittest.TestCase):
    def test_rtf_unicode_and_unknown_text_suffix(self) -> None:
        rtf = rb"{\rtf1\ansi {\fonttbl{\f0 SimSun;}}\f0 \u24212?\u25910?\par Second line\par}"
        doc = documents._read_document_raw(Path("note.rtf"), rtf)  # noqa: SLF001
        self.assertTrue(doc.ok)
        self.assertIn("应收", doc.text)
        self.assertIn("Second line", doc.text)

        doc = documents._read_document_raw(Path("export.weird"),  # noqa: SLF001
                                           "未知后缀但内容是纯文本".encode())
        self.assertTrue(doc.ok)
        self.assertIn("未知后缀", doc.text)

    def test_odf_epub_and_email(self) -> None:
        odt = _zip_bytes({"content.xml": "<text:p>营收 100 万元</text:p>"})
        doc = documents._read_document_raw(Path("a.odt"), odt)  # noqa: SLF001
        self.assertTrue(doc.ok)
        self.assertIn("营收 100 万元", doc.text)

        ods = _zip_bytes({"content.xml": (
            "<table:table-row><table:table-cell><text:p>公司</text:p></table:table-cell>"
            "<table:table-cell><text:p>毛利率</text:p></table:table-cell></table:table-row>"
        )})
        doc = documents._read_document_raw(Path("a.ods"), ods)  # noqa: SLF001
        self.assertIn("公司\t毛利率", doc.text)

        epub = _zip_bytes({"OEBPS/ch1.xhtml": "<h1>第一章</h1><p>知识库内容</p>"})
        doc = documents._read_document_raw(Path("a.epub"), epub)  # noqa: SLF001
        self.assertIn("知识库内容", doc.text)

        mail = ("Subject: =?utf-8?b?5rWL6K+V6YKu5Lu2?=\n"
                "Content-Type: text/plain; charset=utf-8\n\n"
                "正文：应收账款 100 万。\n").encode()
        doc = documents._read_document_raw(Path("a.eml"), mail)  # noqa: SLF001
        self.assertIn("测试邮件", doc.text)
        self.assertIn("应收账款 100 万", doc.text)

    def test_image_goes_through_ocr(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp) / "scan.png"
            image.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 80)
            result = ocr.OcrResult(text="图片里的应收账款 100 万元。", pages=1, engine="fake")
            with mock.patch.object(ocr, "enabled", return_value=True), \
                    mock.patch.object(ocr, "supports", return_value=True), \
                    mock.patch.object(ocr, "ocr_bytes", return_value=result):
                doc = documents.read_document(image)
            self.assertTrue(doc.ok)
            self.assertEqual(doc.kind, "ocr")
            self.assertIn("应收账款", doc.text)

    def test_unknown_binary_is_reported_not_crashing(self) -> None:
        doc = documents._read_document_raw(Path("raw.bin"), b"\x00\x01\x02" * 100)  # noqa: SLF001
        self.assertFalse(doc.ok)
        self.assertTrue(doc.note)

    def test_sqlite_tables_are_readable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "data.db"
            con = sqlite3.connect(path)
            con.execute("CREATE TABLE facts(company TEXT, revenue INTEGER)")
            con.execute("INSERT INTO facts VALUES('甲公司', 100)")
            con.commit()
            con.close()
            doc = documents.read_document(path)
            self.assertTrue(doc.ok, doc.note)
            self.assertIn("甲公司", doc.text)
            self.assertIn("100", doc.text)

    def test_legacy_doc_conversion_when_available(self) -> None:
        textutil = shutil.which("textutil")
        soffice = documents._find_soffice()  # noqa: SLF001
        if not textutil and not soffice:
            self.skipTest("没有 textutil / LibreOffice")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.txt"
            source.write_text("应收账款周转天数 92 天。\n第二行。", encoding="utf-8")
            target = root / "legacy.doc"
            if textutil:
                proc = subprocess.run(
                    [textutil, "-convert", "doc", "-output", str(target), str(source)],
                    capture_output=True, timeout=60,
                )
                created = proc.returncode == 0 and target.is_file()
            else:
                created = False
            if not created and soffice:
                subprocess.run(
                    [soffice, "--headless", "--norestore", "--convert-to", "doc",
                     "--outdir", str(root), str(source)],
                    capture_output=True, timeout=120,
                )
                created = target.is_file()
            if not created:
                self.skipTest("无法生成旧版 .doc 测试文件")
            doc = documents.read_document(target)
            self.assertTrue(doc.ok, doc.note)
            self.assertIn("应收账款", doc.text)

    def test_legacy_xls_conversion_when_libreoffice_available(self) -> None:
        soffice = documents._find_soffice()  # noqa: SLF001
        if not soffice:
            self.skipTest("没有 LibreOffice")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.csv"
            source.write_text("公司,指标,数值\n甲公司,应收账款周转天数,92\n", encoding="utf-8")
            subprocess.run(
                [soffice, "--headless", "--norestore", "--convert-to", "xls",
                 "--outdir", str(root), str(source)],
                capture_output=True, timeout=120,
            )
            target = root / "source.xls"
            if not target.is_file():
                self.skipTest("LibreOffice 无法生成 .xls 测试文件")
            doc = documents.read_document(target)
            self.assertTrue(doc.ok, doc.note)
            self.assertIn("应收账款周转天数", doc.text)
            fallback, _ = documents._extract_xls_biff(target.read_bytes())  # noqa: SLF001
            self.assertIn("应收账款周转天数", fallback)
            self.assertIn("92", fallback)


class TestArchiveIngestion(unittest.TestCase):
    def test_image_is_indexed_through_ocr(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "kb"
            project = kb.ensure_project(root, "图片")
            image = project / kb.MATERIALS_DIRNAME / "scan.png"
            image.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 80)
            result = ocr.OcrResult(text="图片 OCR：应收账款 100 万元。", pages=1, engine="fake")
            with mock.patch.object(ocr, "enabled", return_value=True), \
                    mock.patch.object(ocr, "supports", return_value=True), \
                    mock.patch.object(ocr, "ocr_bytes", return_value=result):
                stats = kb.index([str(project / kb.MATERIALS_DIRNAME)],
                                 kb_dir=project, vectors=False)
            self.assertEqual(stats["added"], 1)
            hits = kb.search("应收账款", kb_dir=project, retrieval="bm25")["hits"]
            self.assertTrue(any("100 万元" in hit["text"] for hit in hits))

    def test_recursive_archive_and_path_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "kb"
            project = kb.ensure_project(root, "压缩包")
            materials = project / kb.MATERIALS_DIRNAME
            inner = _zip_bytes({"deep/c.md": "内层压缩包：净利润 300 万元。"})
            archive = _zip_bytes({
                "资料/2024/report.md": "压缩包外层：营业收入 900 万元。",
                "inner.zip": inner,
                "../escape.md": "不应被展开",
            })
            (materials / "bundle.zip").write_bytes(archive)

            stats = kb.index([str(materials)], kb_dir=project, vectors=False)
            self.assertGreaterEqual(stats["archives"], 2)
            self.assertGreaterEqual(stats["extracted"], 3)
            self.assertFalse((root.parent / "escape.md").exists())
            for query, expected in (("营业收入", "900 万元"), ("净利润", "300 万元")):
                hits = kb.search(query, kb_dir=project, retrieval="bm25")["hits"]
                self.assertTrue(any(expected in hit["text"] for hit in hits), hits)

    def test_changed_archive_removes_stale_extracted_content(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "kb"
            project = kb.ensure_project(root, "压缩包更新")
            materials = project / kb.MATERIALS_DIRNAME
            archive = materials / "bundle.zip"
            archive.write_bytes(_zip_bytes({"a.md": "旧版本唯一词：毛利率 10%。"}))
            kb.index([str(materials)], kb_dir=project, vectors=False)
            archive.write_bytes(_zip_bytes({"a.md": "新版本唯一词：毛利率 60%。"}))
            kb.index([str(materials)], kb_dir=project, vectors=False)

            old = kb.search("旧版本唯一词", kb_dir=project, retrieval="bm25")["hits"]
            self.assertFalse(any("旧版本唯一词" in hit["text"] for hit in old))
            new = kb.search("新版本唯一词", kb_dir=project, retrieval="bm25")["hits"]
            self.assertTrue(any("新版本唯一词" in hit["text"] for hit in new))

    def test_iter_files_keeps_unknown_but_skips_junk(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "note.weird").write_text("内容", encoding="utf-8")
            (root / ".DS_Store").write_bytes(b"x")
            (root / "~$lock.docx").write_bytes(b"x")
            (root / "Thumbs.db").write_bytes(b"x")
            (root / "__MACOSX").mkdir()
            (root / "__MACOSX" / "junk.md").write_text("junk", encoding="utf-8")
            names = {p.name for p in kb.iter_files([root])}
            self.assertEqual(names, {"note.weird"})


if __name__ == "__main__":
    unittest.main()
