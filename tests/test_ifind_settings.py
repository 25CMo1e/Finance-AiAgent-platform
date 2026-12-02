"""iFinD API Key 本机设置：不回显、保留配置结构、支持直接替换。"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from comps_agent import ifind_settings

OLD_KEY = "old-test-ifind-key-123"
NEW_KEY = "new-test-ifind-key-456"


class IfindSettingsCase(unittest.TestCase):
    def setUp(self) -> None:
        self.skill = Path(tempfile.mkdtemp(prefix="ifind-settings-"))
        self.addCleanup(shutil.rmtree, self.skill, True)
        self.env = mock.patch.dict(
            os.environ, {"IFIND_MCP_SKILL_DIR": str(self.skill)}
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        self.path = self.skill / "mcp_config.json"

    def write_config(self, payload: dict, *, indent: int = 2) -> str:
        text = json.dumps(payload, ensure_ascii=False, indent=indent) + "\n"
        self.path.write_text(text, encoding="utf-8")
        return text

    def read_config(self) -> dict:
        return json.loads(self.path.read_text(encoding="utf-8"))


class TestIfindSettings(IfindSettingsCase):
    def test_status_never_returns_the_key(self) -> None:
        self.write_config({
            "mcpServers": {
                "ifind": {
                    "env": {"IFIND_API_KEY": OLD_KEY},
                    "other": "keep",
                }
            }
        })

        status = ifind_settings.status()
        serialized = json.dumps(status, ensure_ascii=False)

        self.assertTrue(status["configured"])
        self.assertEqual(status["field"], "mcpServers.ifind.env.IFIND_API_KEY")
        self.assertNotIn(OLD_KEY, serialized)
        self.assertNotIn("old-test", serialized)

    def test_replaces_key_and_preserves_other_config(self) -> None:
        self.write_config({
            "version": 1,
            "mcpServers": {
                "ifind": {
                    "command": "python",
                    "args": ["server.py"],
                    "auth": {"api_key": OLD_KEY},
                }
            },
            "keep": {"nested": [1, 2, 3]},
        })

        saved = ifind_settings.save_api_key(NEW_KEY)
        payload = self.read_config()

        self.assertTrue(saved["configured"])
        self.assertEqual(
            payload["mcpServers"]["ifind"]["auth"]["api_key"], NEW_KEY
        )
        self.assertEqual(payload["mcpServers"]["ifind"]["command"], "python")
        self.assertEqual(payload["mcpServers"]["ifind"]["args"], ["server.py"])
        self.assertEqual(payload["keep"], {"nested": [1, 2, 3]})
        self.assertNotIn(OLD_KEY, self.path.read_text(encoding="utf-8"))

    def test_authorization_field_keeps_bearer_prefix(self) -> None:
        self.write_config({
            "mcpServers": {
                "ifind": {
                    "headers": {"authorization": f"Bearer {OLD_KEY}"}
                }
            }
        })

        ifind_settings.save_api_key(NEW_KEY)
        payload = self.read_config()

        self.assertEqual(
            payload["mcpServers"]["ifind"]["headers"]["authorization"],
            f"Bearer {NEW_KEY}",
        )

    def test_unknown_schema_fails_without_modifying_file(self) -> None:
        original = self.write_config({"unrelated": {"value": True}})

        with self.assertRaisesRegex(ValueError, "未找到可识别的 API Key 字段"):
            ifind_settings.save_api_key(NEW_KEY)

        self.assertEqual(self.path.read_text(encoding="utf-8"), original)

    def test_empty_key_is_rejected(self) -> None:
        self.write_config({"api_key": OLD_KEY})

        with self.assertRaisesRegex(ValueError, "请输入"):
            ifind_settings.save_api_key("   ")

        self.assertEqual(self.read_config()["api_key"], OLD_KEY)

    def test_supports_versioned_config_directory_and_auth_token(self) -> None:
        nested = self.skill / "config" / "mcp_config.json"
        nested.parent.mkdir()
        self.path = nested
        self.write_config({"auth_token": OLD_KEY})

        status = ifind_settings.status()
        saved = ifind_settings.save_api_key(NEW_KEY)

        self.assertTrue(status["configured"])
        self.assertEqual(status["field"], "auth_token")
        self.assertEqual(status["config_path"], str(nested))
        self.assertTrue(saved["configured"])
        self.assertEqual(self.read_config()["auth_token"], NEW_KEY)

    def test_placeholder_auth_token_is_not_reported_as_configured(self) -> None:
        nested = self.skill / "config" / "mcp_config.json"
        nested.parent.mkdir()
        self.path = nested
        self.write_config({"auth_token": "your_ifind_key"})

        status = ifind_settings.status()

        self.assertFalse(status["configured"])
        self.assertIn("占位符", status["error"])


if __name__ == "__main__":
    unittest.main()
