import csv
import io
import json
import tempfile
import threading
import unittest
import urllib.request
import zipfile
from pathlib import Path
from unittest import mock

from comps_agent import kb_export
from comps_agent.gui import build_server


def sample_result() -> dict:
    periods = ["2024-06", "2024-12-31", "2025-06-30"]
    row = {
        "metric": "货币资金",
        "values": [
            {"period": "2024-06", "value": 100.0, "display": "100", "source": 1},
            {"period": "2024-12-31", "value": 120.0, "display": "120", "source": 2},
            {"period": "2025-06-30", "value": 150.0, "display": "150", "source": 3},
        ],
        "changes": [
            {"from": "2024-06", "to": "2024-12-31",
             "delta_value": 20.0, "delta_display": "+20.00", "pct_display": "+20.00%"},
            {"from": "2024-12-31", "to": "2025-06-30",
             "delta_value": 30.0, "delta_display": "+30.00", "pct_display": "+25.00%"},
        ],
        "sources": [1, 2, 3],
        "requested": True,
    }
    group = {
        "report_type": "资产负债表",
        "basis": "期末余额",
        "rows": [row],
        "note": "",
    }
    return {
        "question": "aa有限公司三期报表如何变化",
        "answer": "## 结论\n\n货币资金持续增长 [1][2][3]。\n\n## 关注点\n\n期间口径需核对。",
        "answer_source": "llm",
        "scope": "aa",
        "retrieval": "hybrid",
        "llm": {"model": "Qwen3.8-Flash-Next-bQzB", "used": True},
        "periods": periods,
        "comparison": {
            "available": True,
            "periods": periods,
            "groups": [group],
            "all_groups": [group],
            "counts": {"key": 1, "all": 1},
            "coverage": {
                "2024-06": ["资产负债表"],
                "2024-12-31": ["资产负债表"],
                "2025-06-30": ["资产负债表"],
            },
            "notes": ["变化率按相邻期间逐段计算。"],
            "charts": [{
                "title": "资产负债表关键指标（万元）",
                "svg": (
                    '<svg xmlns="http://www.w3.org/2000/svg" width="320" height="160">'
                    '<text x="10" y="30">2024-06 / 2024-12-31 / 2025-06-30</text>'
                    "</svg>"
                ),
            }],
            "markdown": "",
        },
        "citations": [
            {"index": 1, "source": "202406.xlsx", "section": "资产负债表",
             "project": "aa", "text": "货币资金 100", "used": True},
            {"index": 2, "source": "202412.docx", "section": "资产负债表",
             "project": "aa", "text": "货币资金 120", "used": True},
            {"index": 3, "source": "202506.xlsx", "section": "资产负债表",
             "project": "aa", "text": "货币资金 150", "used": True},
            {"index": 4, "source": "unused.xlsx", "section": "其他",
             "project": "aa", "text": "仅召回未使用", "used": False},
        ],
    }


class KbExportTests(unittest.TestCase):
    def test_markdown_contains_answer_all_periods_changes_and_sources(self) -> None:
        markdown = kb_export.build_markdown(sample_result())

        self.assertIn("# aa有限公司三期报表如何变化", markdown)
        self.assertIn("货币资金持续增长", markdown)
        self.assertIn("2024-06", markdown)
        self.assertIn("2024-12-31", markdown)
        self.assertIn("2025-06-30", markdown)
        self.assertIn("+30.00", markdown)
        self.assertIn("+25.00%", markdown)
        self.assertIn("[1] 202406.xlsx", markdown)
        self.assertIn("货币资金 150", markdown)
        self.assertNotIn("仅召回未使用", markdown)
        self.assertIn("由知识库问答生成", markdown)
        self.assertNotIn("![](", markdown)

    def test_csv_contains_comparison_values_and_adjacent_changes(self) -> None:
        payload = kb_export.build_csv(sample_result())
        rows = list(csv.reader(io.StringIO(payload.decode("utf-8-sig"))))

        self.assertEqual(rows[0][:3], ["报表", "指标", "口径"])
        self.assertIn("2025-06-30", rows[0])
        self.assertIn("2024-12-31→2025-06-30 变化额", rows[0])
        self.assertEqual(rows[1][:3], ["资产负债表", "货币资金", "期末余额"])
        self.assertIn("100", rows[1])
        self.assertIn("150", rows[1])
        self.assertIn("+30.00", rows[1])
        self.assertIn("+25.00%", rows[1])

    def test_docx_export_is_a_downloadable_word_document(self) -> None:
        exported = kb_export.export_answer(sample_result(), "docx")

        self.assertEqual(exported["content_type"], kb_export.CONTENT_TYPES["docx"])
        self.assertTrue(exported["filename"].endswith(".docx"))
        self.assertTrue(exported["body"].startswith(b"PK"))
        with zipfile.ZipFile(io.BytesIO(exported["body"])) as archive:
            document = archive.read("word/document.xml").decode("utf-8")
        self.assertIn("aa有限公司三期报表如何变化", document)
        self.assertIn("货币资金", document)
        self.assertIn("2025-06-30", document)

    def test_archive_saves_docx_into_selected_project_and_indexes_it(self) -> None:
        indexed = {}

        def fake_index(paths, kb_dir):
            indexed["paths"] = list(paths)
            indexed["kb_dir"] = Path(kb_dir)
            return {"ok": True, "result": {"added": 1, "chunks": 3}}

        with tempfile.TemporaryDirectory() as tmp:
            outcome = kb_export.archive_answer(
                sample_result(), "aa", kb_root=Path(tmp), index_fn=fake_index)
            saved = Path(outcome["path"])

            self.assertTrue(saved.is_file())
            self.assertTrue(saved.name.endswith(".docx"))
            self.assertEqual(outcome["category"], "aa")
            self.assertTrue(outcome["ok"])
            self.assertEqual(indexed["paths"], [str(saved)])
            self.assertEqual(indexed["kb_dir"].name, "aa")

    def test_unsupported_export_format_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            kb_export.export_answer(sample_result(), "pdf")


class KbExportHttpTests(unittest.TestCase):
    def test_export_route_returns_markdown_attachment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            httpd = build_server(
                "127.0.0.1", 0,
                session_root=Path(tmp) / "sessions",
                token="",
            )
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{httpd.server_address[1]}"
            try:
                request = urllib.request.Request(
                    base + "/api/kb/export",
                    data=json.dumps({
                        "format": "md",
                        "result": sample_result(),
                    }).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(request) as response:
                    body = response.read().decode("utf-8")
                    disposition = response.headers.get("Content-Disposition", "")
                self.assertIn("attachment", disposition)
                self.assertIn("filename*=UTF-8''", disposition)
                self.assertIn("# aa有限公司三期报表如何变化", body)
            finally:
                httpd.shutdown()
                httpd.server_close()
                thread.join(timeout=2)

    def test_archive_route_passes_result_and_category_to_archive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            httpd = build_server(
                "127.0.0.1", 0,
                session_root=Path(tmp) / "sessions",
                token="",
            )
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{httpd.server_address[1]}"
            try:
                with mock.patch(
                    "comps_agent.kb_export.archive_answer",
                    return_value={
                        "ok": True,
                        "filename": "报告.docx",
                        "category": "aa",
                        "stats": {"added": 1},
                    },
                ) as archive:
                    request = urllib.request.Request(
                        base + "/api/kb/archive",
                        data=json.dumps({
                            "category": "aa",
                            "result": sample_result(),
                        }).encode(),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(request) as response:
                        payload = json.loads(response.read())
                self.assertTrue(payload["ok"])
                self.assertEqual(archive.call_args.args[1], "aa")
            finally:
                httpd.shutdown()
                httpd.server_close()
                thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
