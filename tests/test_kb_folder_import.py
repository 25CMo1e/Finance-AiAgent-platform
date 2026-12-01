"""Folder imports for the knowledge base: nested paths, dedupe and deletion."""

from __future__ import annotations

import base64
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from comps_agent import gui, kb
from tests.test_kb_xlsx import _financial_xlsx_fixture


class TestKbFolderImport(unittest.TestCase):
    def test_report_structure_catalog_and_preview_follow_kb_scope(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "kb"
            project = kb.ensure_project(root, "aa")
            target = project / kb.MATERIALS_DIRNAME / "资产负债表.xlsx"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(_financial_xlsx_fixture(
                "2025年6月30日", "115,698,755.64", "79,191,670.70"))
            kb.index([str(target)], kb_dir=project, vectors=False)

            with mock.patch.object(gui, "KB_DIR", root):
                status = gui._kb_info()
                catalog = gui._kb_table_catalog()
                table = catalog["tables"][0]
                preview = gui._kb_table_preview(
                    table["project_key"], table["id"], limit=1)

            self.assertEqual(status["tables"], 1)
            self.assertEqual(status["files"][0]["tables"], 1)
            self.assertEqual(catalog["count"], 1)
            self.assertEqual(table["period"], "2025-06-30")
            self.assertEqual(table["report_type"], "资产负债表")
            self.assertEqual(preview["rows"][0]["values"]["项目"], "货币资金")

    def test_nested_paths_keep_same_named_files_apart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            materials = Path(tmp) / "materials"
            first = gui._save_kb_upload("集团资料/2024/年报.pdf", b"2024", materials)
            second = gui._save_kb_upload("集团资料/2025/年报.pdf", b"2025", materials)

            root = materials.resolve()
            self.assertEqual(first.relative_to(root).as_posix(), "集团资料/2024/年报.pdf")
            self.assertEqual(second.relative_to(root).as_posix(), "集团资料/2025/年报.pdf")
            self.assertEqual(first.read_bytes(), b"2024")
            self.assertEqual(second.read_bytes(), b"2025")

    def test_upload_paths_cannot_escape_materials(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            materials = Path(tmp) / "materials"
            for name in ("../../etc/passwd.txt", "/tmp/absolute.md", "C:\\temp\\note.md"):
                saved = gui._save_kb_upload(name, b"safe", materials)
                saved.resolve().relative_to(materials.resolve())
                self.assertTrue(saved.is_file())
            self.assertFalse((Path(tmp) / "passwd.txt").exists())

    def test_recursive_directory_index_and_relative_listing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "kb"
            project = kb.ensure_project(root, "文件夹入库")
            materials = project / kb.MATERIALS_DIRNAME
            nested = materials / "集团资料" / "2024"
            nested.mkdir(parents=True)
            (nested / "经营分析.md").write_text(
                "甲公司应收账款周转天数 92 天，回款节奏较去年明显放缓。"
                "经营分析认为需要继续跟踪下游客户的账期变化。\n",
                encoding="utf-8",
            )
            deeper = materials / "集团资料" / "2024" / "底稿"
            deeper.mkdir(parents=True)
            (deeper / "风控意见.md").write_text(
                "风控意见：应收账款周转天数 140 天，回款进一步放缓，"
                "建议收紧信用政策并逐月复核逾期客户。\n",
                encoding="utf-8",
            )

            stats = kb.index([str(materials)], kb_dir=project, vectors=False)
            self.assertEqual(stats["added"], 2)
            self.assertEqual(kb.stats(project)["documents"], 2)
            hits = kb.search("应收账款周转天数", kb_dir=project, top_k=5,
                             retrieval="bm25")["hits"]
            self.assertTrue(hits)

            with mock.patch.object(gui, "KB_DIR", root):
                listing = gui._kb_info()
            names = {item["rel_path"] for item in listing["files"]}
            self.assertEqual(names, {"集团资料/2024/经营分析.md",
                                     "集团资料/2024/底稿/风控意见.md"})
            self.assertTrue(all(item["deletable"] for item in listing["files"]))

    def test_delete_uses_nested_relative_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "kb"
            project = kb.ensure_project(root, "文件夹入库")
            target = project / kb.MATERIALS_DIRNAME / "集团资料" / "2024" / "年报.md"
            target.parent.mkdir(parents=True)
            target.write_text("应收账款周转天数 92 天。", encoding="utf-8")

            with mock.patch.object(gui, "KB_DIR", root), \
                    mock.patch.object(gui.tools, "call",
                                      return_value={"ok": True, "result": {}}):
                result = gui._kb_delete({"name": "集团资料/2024/年报.md",
                                         "category": "文件夹入库"})

            self.assertTrue(result.get("ok"), result)
            self.assertEqual(result.get("removed"), "集团资料/2024/年报.md")
            self.assertFalse(target.exists())

    def test_upload_payload_keeps_nested_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "kb"
            payload = {
                "category": "文件夹入库",
                "files": [{
                    "name": "2024/底稿/经营分析.md",
                    "data": base64.b64encode("应收账款周转天数 92 天。".encode()).decode(),
                }],
            }
            with mock.patch.object(gui, "KB_DIR", root), \
                    mock.patch.object(gui.tools, "call",
                                      return_value={"ok": True, "result": {}}):
                result = gui._kb_upload(payload)

            self.assertTrue(result.get("saved"), result)
            project = kb.ensure_project(root, "文件夹入库")
            saved = project / kb.MATERIALS_DIRNAME / "2024" / "底稿" / "经营分析.md"
            self.assertEqual(saved.read_text(encoding="utf-8"), "应收账款周转天数 92 天。")


if __name__ == "__main__":
    unittest.main()
