"""Node 桥接层与 iFinD 1.6.0 Skill 目录结构兼容性测试。"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BRIDGE = ROOT / "comps_agent" / "mcp_bridge.js"
FAKE_BRIDGE = """
module.exports = {
  listTools: async (serverType) => ({
    ok: true,
    status_code: 200,
    data: { result: { tools: [{ name: `tool-${serverType}` }] } },
  }),
  call: async (serverType, toolName, params) => ({
    ok: true,
    status_code: 200,
    data: { serverType, toolName, params },
  }),
};
"""


@unittest.skipUnless(shutil.which("node"), "Node.js is required")
class McpBridgeCompatibilityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="mcp-bridge-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.skill = self.tmp / "ifind-finance-data"
        self.skill.mkdir()

    def run_bridge(self, payload: dict) -> dict:
        env = dict(os.environ)
        env["IFIND_MCP_SKILL_DIR"] = str(self.skill)
        proc = subprocess.run(
            ["node", str(BRIDGE)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=10,
            env=env,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def test_loads_version_1_6_scripts_call_node(self) -> None:
        scripts = self.skill / "scripts"
        scripts.mkdir()
        (scripts / "call-node.js").write_text(FAKE_BRIDGE, encoding="utf-8")

        result = self.run_bridge({"mode": "list_tools", "server_type": "stock"})

        self.assertTrue(result["ok"])
        self.assertEqual(
            result["data"]["result"]["tools"][0]["name"], "tool-stock"
        )

    def test_still_loads_legacy_root_call_node(self) -> None:
        (self.skill / "call-node.js").write_text(FAKE_BRIDGE, encoding="utf-8")

        result = self.run_bridge({"mode": "list_tools", "server_type": "news"})

        self.assertTrue(result["ok"])
        self.assertEqual(
            result["data"]["result"]["tools"][0]["name"], "tool-news"
        )


if __name__ == "__main__":
    unittest.main()