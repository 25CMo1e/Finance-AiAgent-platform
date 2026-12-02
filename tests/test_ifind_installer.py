"""内置 iFinD Skill 安装器测试。"""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from comps_agent import ifind_installer


class IfindInstallerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="ifind-installer-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.source = self.tmp / "source"
        self.target = self.tmp / "target"
        (self.source / "scripts").mkdir(parents=True)
        (self.source / "config").mkdir()
        (self.source / "references").mkdir()
        (self.source / "SKILL.md").write_text("skill\n", encoding="utf-8")
        (self.source / "scripts" / "call-node.js").write_text(
            "module.exports = {};\n", encoding="utf-8"
        )
        (self.source / "config" / "mcp_config.json").write_text(
            '{\n  "auth_token": ""\n}\n', encoding="utf-8"
        )
        (self.source / "config" / "skill_env_config.json").write_text(
            '{\n  "agent_name": ""\n}\n', encoding="utf-8"
        )
        (self.source / "references" / "stock.md").write_text(
            "stock\n", encoding="utf-8"
        )

    def test_new_target_installs_bundled_layout_and_sets_agent_name(self) -> None:
        result = ifind_installer.ensure_installed(
            source=self.source, target=self.target
        )

        self.assertTrue(result.created)
        self.assertTrue((self.target / "SKILL.md").is_file())
        self.assertTrue((self.target / "scripts" / "call-node.js").is_file())
        payload = json.loads(
            (self.target / "config" / "skill_env_config.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(payload["agent_name"], "codex")
        self.assertIn("references/stock.md", result.copied)

    def test_existing_config_and_key_are_never_overwritten(self) -> None:
        (self.target / "config").mkdir(parents=True)
        config = self.target / "config" / "mcp_config.json"
        original = '{\n  "auth_token": "keep-this-user-key"\n}\n'
        config.write_text(original, encoding="utf-8")
        (self.target / "SKILL.md").write_text("custom\n", encoding="utf-8")

        result = ifind_installer.ensure_installed(
            source=self.source, target=self.target
        )

        self.assertEqual(config.read_text(encoding="utf-8"), original)
        self.assertEqual(
            (self.target / "SKILL.md").read_text(encoding="utf-8"), "custom\n"
        )
        self.assertTrue((self.target / "scripts" / "call-node.js").is_file())
        self.assertIn("scripts/call-node.js", result.copied)

    def test_second_run_is_idempotent(self) -> None:
        first = ifind_installer.ensure_installed(
            source=self.source, target=self.target
        )
        second = ifind_installer.ensure_installed(
            source=self.source, target=self.target
        )

        self.assertTrue(first.changed)
        self.assertFalse(second.changed)

    def test_bundled_template_has_no_personal_key(self) -> None:
        bundled = ifind_installer.BUNDLED_SKILL_DIR
        payload = json.loads(
            (bundled / "config" / "mcp_config.json").read_text(encoding="utf-8")
        )
        self.assertEqual(payload.get("auth_token"), "")
        self.assertTrue((bundled / "scripts" / "call-node.js").is_file())


if __name__ == "__main__":
    unittest.main()