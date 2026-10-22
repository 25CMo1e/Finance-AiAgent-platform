import tempfile
import time
import unittest
import json
import threading
import http.cookiejar
import urllib.request
from pathlib import Path

from comps_agent.agent_api import (
    AgentApiService,
    agent_chat_payload,
    peer_report_request,
)
from comps_agent.gui import build_server
from comps_agent.plan import Entity, Plan


def fake_turn(session, message):
    session.append_message("user", message)
    session.append_event("completed", "完成")
    session.append_message("assistant", "回答：" + message)
    return {"answer": "回答：" + message, "tool_calls": 0}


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

    def test_report_artifact_render_rejects_traversal(self):
        session = self.service.sessions.create(owner="browser-a")
        with self.assertRaises(ValueError):
            self.service.render_artifact(
                session.id, "../session.json", owner="browser-a"
            )

    def test_chart_images_resolve_to_session_artifact_urls(self):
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
        expected = (
            f"/api/agent/sessions/{session.id}/files/reports/charts/valuation.svg"
        )
        self.assertIn(expected, html)

        session.append_message("assistant", "![估值图](charts/valuation.svg)")
        loaded = self.service.get_session(session.id, owner="browser-a")
        self.assertIn(expected, loaded["messages"][0]["content_html"])

    def test_http_routes_create_session_and_start_chat(self):
        httpd = build_server(
            "127.0.0.1",
            0,
            runs_dir=Path(self.tmp.name) / "runs",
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
                    {"session_id": session_id, "message": "查同花顺"}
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
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=2)
