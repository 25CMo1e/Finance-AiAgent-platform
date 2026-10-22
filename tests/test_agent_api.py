import tempfile
import time
import unittest
import json
import threading
import http.cookiejar
import urllib.error
import urllib.request
import base64
from pathlib import Path
from unittest import mock

from comps_agent import tools
from comps_agent.agent_api import (
    AgentApiService,
    agent_chat_payload,
    peer_report_request,
)
from comps_agent.documents import DocText
from comps_agent.gui import build_server
from comps_agent.plan import Entity, Plan


def fake_turn(session, message, context="", attachments=None):
    session.append_message(
        "user",
        message,
        attachments=attachments or [],
    )
    session.append_event("completed", "完成")
    answer = "回答：" + message + (f"\n上下文：{context}" if context else "")
    session.append_message("assistant", answer)
    return {"answer": answer, "tool_calls": 0}


class AgentApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.service = AgentApiService(
            Path(self.tmp.name) / "sessions",
            turn_runner=fake_turn,
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_payload_requires_message_and_session(self):
        with self.assertRaises(ValueError):
            agent_chat_payload({})
        payload = agent_chat_payload(
            {"session_id": "abcdef123456", "message": "查同花顺"}
        )
        self.assertEqual(payload["message"], "查同花顺")

    def test_formal_report_request_extracts_target_and_peers(self):
        def fake_parse(prompt, use_llm=True):
            return Plan(
                target=Entity("同花顺", ticker="300033.SZ"),
                peers=[Entity("东方财富", ticker="300059.SZ")],
                sector="金融信息服务",
            )

        request = peer_report_request(
            "对同花顺做同行分析，可比公司包括东方财富",
            parse_fn=fake_parse,
        )
        self.assertEqual(request["target"], "300033.SZ")
        self.assertEqual(request["peers"], ["300059.SZ"])
        self.assertIsNone(peer_report_request("同花顺最近有什么新闻"))

    def test_sync_chat_creates_resumable_session_and_job(self):
        session = self.service.create_session(owner="browser-a")
        job = self.service.start_chat(
            session.id,
            "查同花顺",
            owner="browser-a",
            run_async=False,
        )
        self.assertEqual(job.state, "done")
        loaded = self.service.get_session(session.id, owner="browser-a")
        self.assertEqual(loaded["messages"][-1]["content"], "回答：查同花顺")
        self.assertEqual(loaded["events"][-1]["kind"], "completed")

    def test_session_owner_is_enforced(self):
        session = self.service.create_session(owner="browser-a")
        with self.assertRaises(PermissionError):
            self.service.get_session(session.id, owner="browser-b")
        with self.assertRaises(PermissionError):
            self.service.start_chat(
                session.id, "查同花顺", owner="browser-b", run_async=False
            )

    def test_async_job_can_be_polled(self):
        session = self.service.create_session(owner="browser-a")
        job = self.service.start_chat(
            session.id, "测试", owner="browser-a", run_async=True
        )
        deadline = time.time() + 2
        while job.state in {"queued", "running"} and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(job.state, "done")
        self.assertEqual(self.service.get_job(job.id, owner="browser-a").state, "done")

    def test_session_summary_lists_artifacts(self):
        session = self.service.sessions.load(
            self.service.create_session(owner="browser-a").id,
            owner="browser-a",
        )
        session.save_artifact("reports", "report", {"ok": True})
        loaded = self.service.get_session(session.id, owner="browser-a")
        self.assertEqual(loaded["artifacts"][0]["path"], "reports/report.json")

    def test_uploaded_files_are_saved_parsed_and_passed_as_context(self):
        parsed_paths = []

        def reader(paths, log=None):
            parsed_paths.extend(Path(item) for item in paths)
            return [
                DocText(
                    name="report.txt",
                    kind="txt",
                    text="营业收入为 100 万元",
                    ok=True,
                    note="本地解析",
                )
            ]

        captured = {}

        def turn(session, message, context="", attachments=None):
            captured["context"] = context
            captured["attachments"] = attachments
            session.append_message("user", message, attachments=attachments or [])
            session.append_message("assistant", "已读取文件")
            return {"answer": "已读取文件", "tool_calls": 0}

        service = AgentApiService(
            Path(self.tmp.name) / "upload-sessions",
            turn_runner=turn,
            document_reader=reader,
            context_builder=lambda docs: "### 文件：report.txt\n" + docs[0].text,
        )
        session = service.create_session(owner="browser-a")
        job = service.start_chat(
            session.id,
            "这份财报的风险是什么？",
            owner="browser-a",
            uploads=[("report.txt", "营业收入为 100 万元".encode("utf-8"))],
            run_async=False,
        )

        self.assertEqual(job.state, "done")
        self.assertEqual(len(parsed_paths), 1)
        self.assertTrue(parsed_paths[0].is_file())
        self.assertIn("营业收入为 100 万元", captured["context"])
        self.assertEqual(captured["attachments"][0]["name"], "report.txt")
        loaded = service.get_session(session.id, owner="browser-a")
        self.assertEqual(
            loaded["messages"][0]["attachments"][0]["kind"], "txt"
        )

    def test_text_upload_uses_local_parser_before_ocr(self):
        with mock.patch.object(
            tools, "AUDIT_LOG", Path(self.tmp.name) / "audit.jsonl"
        ), mock.patch("comps_agent.documents._try_ocr") as ocr:
            service = AgentApiService(
                Path(self.tmp.name) / "local-first",
                turn_runner=fake_turn,
            )
            session = service.create_session(owner="browser-a")
            job = service.start_chat(
                session.id,
                "总结这份文件",
                owner="browser-a",
                uploads=[("note.txt", "营业收入 100 万元".encode("utf-8"))],
                run_async=False,
            )
        self.assertEqual(job.state, "done")
        loaded = service.get_session(session.id, owner="browser-a")
        self.assertEqual(loaded["messages"][0]["attachments"][0]["kind"], "txt")
        self.assertIn("营业收入 100 万元", loaded["messages"][-1]["content"])
        ocr.assert_not_called()

    def test_chinese_upload_name_uses_safe_artifact_id(self):
        service = AgentApiService(
            Path(self.tmp.name) / "chinese-upload",
            turn_runner=fake_turn,
            document_reader=lambda paths, log=None: [
                DocText(
                    name=Path(paths[0]).name,
                    kind="txt",
                    text="中文附件正文",
                    ok=True,
                )
            ],
            context_builder=lambda docs: docs[0].text,
        )
        session = service.create_session(owner="browser-a")
        job = service.start_chat(
            session.id,
            "总结附件",
            owner="browser-a",
            uploads=[("谱析光晶23年度.txt", "中文附件正文".encode("utf-8"))],
            run_async=False,
        )
        self.assertEqual(job.state, "done", job.error)
        parsed = list((session.directory / "uploads").glob("*-parsed.json"))
        self.assertEqual(len(parsed), 1)

    def test_assistant_messages_include_safe_rendered_html(self):
        session = self.service.sessions.create(owner="browser-a")
        session.append_message(
            "assistant",
            "|公司|营收|\n|---|---:|\n|同花顺|10|\n<script>alert(1)</script>",
        )
        loaded = self.service.get_session(session.id, owner="browser-a")
        html = loaded["messages"][0]["content_html"]
        self.assertIn("<table", html)
        self.assertIn("同花顺", html)
        self.assertNotIn("<script", html)

    def test_report_artifact_can_be_rendered_safely(self):
        session = self.service.sessions.create(owner="browser-a")
        report = session.directory / "reports" / "report.md"
        report.parent.mkdir(parents=True)
        report.write_text(
            "# 报告\n\n|公司|营收|\n|---|---:|\n|同花顺|10|",
            encoding="utf-8",
        )
        html = self.service.render_artifact(
            session.id, "reports/report.md", owner="browser-a"
        )
        self.assertIn("<table", html)
        self.assertIn("同花顺", html)

    def test_legacy_session_attaches_final_report_files_to_last_answer(self):
        session = self.service.sessions.create(owner="browser-a")
        session.append_message("assistant", "旧报告回答")
        report = session.directory / "reports" / "report.md"
        chart = session.directory / "reports" / "charts" / "valuation.svg"
        chart.parent.mkdir(parents=True)
        report.write_text("# 报告", encoding="utf-8")
        chart.write_text("<svg></svg>", encoding="utf-8")
        upload = session.directory / "uploads" / "用户附件.docx"
        upload.parent.mkdir(parents=True)
        upload.write_bytes(b"x")
        loaded = self.service.get_session(session.id, owner="browser-a")
        artifacts = loaded["messages"][-1]["artifacts"]
        self.assertTrue(any(item["path"] == "reports/report.md" for item in artifacts))
        self.assertTrue(any(item["path"].endswith("valuation.svg") for item in artifacts))
        self.assertFalse(any(item["path"].startswith("uploads/") for item in artifacts))

    def test_report_artifact_render_rejects_traversal(self):
        session = self.service.sessions.create(owner="browser-a")
        with self.assertRaises(ValueError):
            self.service.render_artifact(
                session.id, "../session.json", owner="browser-a"
            )

    def test_chart_images_embed_as_data_uri(self):
        session = self.service.sessions.create(owner="browser-a")
        chart = session.directory / "reports" / "charts" / "valuation.svg"
        chart.parent.mkdir(parents=True)
        chart.write_text(
            '<svg xmlns="http://www.w3.org/2000/svg"></svg>',
            encoding="utf-8",
        )
        report = session.directory / "reports" / "report.md"
        report.write_text(
            "![估值图](charts/valuation.svg)",
            encoding="utf-8",
        )
        html = self.service.render_artifact(
            session.id, "reports/report.md", owner="browser-a"
        )
        self.assertIn("data:image/svg+xml;base64,", html)

        session.append_message("assistant", "![估值图](charts/valuation.svg)")
        loaded = self.service.get_session(session.id, owner="browser-a")
        self.assertIn(
            "data:image/svg+xml;base64,",
            loaded["messages"][0]["content_html"],
        )

    def test_make_chart_writes_under_session_artifact_root(self):
        session = self.service.sessions.create(owner="browser-a")
        tools.set_artifact_root(session.directory)
        try:
            out = tools.call(
                "make_chart",
                kind="bar",
                categories=["A", "B"],
                series=[{"name": "值", "values": [1, 2]}],
                out_path="charts/session_chart.svg",
                title="会话图表",
            )
        finally:
            tools.set_artifact_root(None)
        self.assertTrue(out["ok"], out)
        self.assertTrue(
            (session.directory / "reports" / "charts" / "session_chart.svg").is_file()
        )

    def test_legacy_root_chart_is_materialized_into_session(self):
        legacy_root = Path(self.tmp.name) / "legacy-charts"
        legacy_root.mkdir()
        (legacy_root / "legacy.svg").write_text(
            '<svg xmlns="http://www.w3.org/2000/svg"></svg>',
            encoding="utf-8",
        )
        session = self.service.sessions.create(owner="browser-a")
        session.append_message(
            "assistant",
            "![旧图](charts/legacy.svg)",
        )
        with mock.patch("comps_agent.agent_api.LEGACY_CHART_ROOT", legacy_root):
            loaded = self.service.get_session(session.id, owner="browser-a")
        self.assertTrue(
            (session.directory / "reports" / "charts" / "legacy.svg").is_file()
        )
        self.assertIn("data:image/svg+xml;base64,", loaded["messages"][0]["content_html"])

    def test_http_routes_create_session_and_start_chat(self):
        httpd = build_server(
            "127.0.0.1",
            0,
            session_root=Path(self.tmp.name) / "sessions",
            token="",
            agent_service=self.service,
        )
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
        )
        try:
            req = urllib.request.Request(
                base + "/api/agent/sessions",
                data=b"{}",
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with opener.open(req) as resp:
                created = json.loads(resp.read())
            session_id = created["session_id"]

            req = urllib.request.Request(
                base + "/api/agent/chat",
                data=json.dumps(
                    {
                        "session_id": session_id,
                        "message": "总结附件",
                        "files": [{
                            "name": "note.txt",
                            "data": base64.b64encode(
                                "营收 100 万元".encode("utf-8")
                            ).decode(),
                        }],
                    }
                ).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with opener.open(req) as resp:
                job = json.loads(resp.read())
            deadline = time.time() + 2
            while time.time() < deadline:
                with opener.open(
                    base + "/api/agent/jobs/" + job["job_id"]
                ) as resp:
                    state = json.loads(resp.read())
                if state["state"] in {"done", "error"}:
                    break
                time.sleep(0.01)
            self.assertEqual(state["state"], "done")
            self.assertIn("营收 100 万元", state["result"]["answer"])
            session = self.service.sessions.load(session_id)
            report = session.directory / "reports" / "report.md"
            report.parent.mkdir(parents=True, exist_ok=True)
            report.write_text("# 报告", encoding="utf-8")
            with opener.open(
                base
                + f"/api/agent/sessions/{session_id}/files/reports/report.md?download=1"
            ) as resp:
                self.assertIn(
                    "attachment",
                    resp.headers.get("Content-Disposition", ""),
                )
            chart = session.directory / "reports" / "charts" / "valuation.svg"
            chart.parent.mkdir(parents=True, exist_ok=True)
            chart.write_text("<svg></svg>", encoding="utf-8")
            with opener.open(
                base
                + f"/api/agent/sessions/{session_id}/files/reports/charts/valuation.svg"
            ) as resp:
                self.assertEqual(resp.headers.get_content_type(), "image/svg+xml")

            legacy = urllib.request.Request(
                base + "/api/run",
                data=b"{}",
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as raised:
                opener.open(legacy)
            self.assertEqual(raised.exception.code, 404)
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=2)
