"""网页设置接口的本机保存流程测试。"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

from comps_agent.gui import build_server

OLD_KEY = "old-settings-api-key-123"
NEW_KEY = "new-settings-api-key-456"


class IfindSettingsApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="ifind-settings-api-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.skill = self.tmp / "skill"
        (self.skill / "config").mkdir(parents=True)
        self.config = self.skill / "config" / "mcp_config.json"
        self.config.write_text(
            json.dumps({"auth_token": OLD_KEY}), encoding="utf-8"
        )
        self.env = mock.patch.dict(
            os.environ, {"IFIND_MCP_SKILL_DIR": str(self.skill)}
        )
        self.env.start()
        self.addCleanup(self.env.stop)

        self.httpd = build_server(
            "127.0.0.1",
            0,
            session_root=self.tmp / "sessions",
            token="",
        )
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def request_json(self, path: str, payload: dict | None = None) -> dict:
        data = None
        headers = {}
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(self.base + path, data=data, headers=headers)
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.loads(response.read().decode("utf-8"))

    def test_get_and_post_replace_key_without_echoing_it(self) -> None:
        before = self.request_json("/api/settings/ifind")
        self.assertTrue(before["configured"])
        self.assertEqual(before["field"], "auth_token")

        saved = self.request_json(
            "/api/settings/ifind", {"api_key": NEW_KEY}
        )
        self.assertTrue(saved["saved"])
        self.assertTrue(saved["status"]["configured"])
        self.assertNotIn(NEW_KEY, json.dumps(saved, ensure_ascii=False))

        after = self.request_json("/api/settings/ifind")
        self.assertTrue(after["configured"])
        self.assertNotIn(NEW_KEY, json.dumps(after, ensure_ascii=False))
        payload = json.loads(self.config.read_text(encoding="utf-8"))
        self.assertEqual(payload["auth_token"], NEW_KEY)


if __name__ == "__main__":
    unittest.main()