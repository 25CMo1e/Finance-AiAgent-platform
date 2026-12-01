import json
import subprocess
import unittest
from unittest.mock import patch

from comps_agent.mcp_client import MCPClient, MCPError


class FakeCompleted:
    def __init__(self, payload=None, returncode=0, stderr=""):
        self.stdout = json.dumps(payload or {})
        self.returncode = returncode
        self.stderr = stderr


class McpClientTests(unittest.TestCase):
    def setUp(self):
        self.client = MCPClient(skill_dir="/tmp/ifind-skill")

    def test_call_tool_uses_fixed_bridge_and_json_input(self):
        payload = {"ok": True, "status_code": 200, "data": {"result": {}}}
        with patch("subprocess.run", return_value=FakeCompleted(payload)) as run:
            result = self.client.call_tool(
                "stock", "get_stock_info", {"query": "同花顺"}
            )

        self.assertTrue(result["ok"])
        args, kwargs = run.call_args
        self.assertEqual(args[0][0], "node")
        self.assertTrue(args[0][1].endswith("mcp_bridge.js"))
        request = json.loads(kwargs["input"])
        self.assertEqual(request["mode"], "call")
        self.assertEqual(request["server_type"], "stock")
        self.assertEqual(request["tool_name"], "get_stock_info")
        self.assertEqual(request["params"], {"query": "同花顺"})

    def test_list_tools_uses_fixed_bridge(self):
        payload = {"ok": True, "status_code": 200, "data": {"result": {"tools": []}}}
        with patch("subprocess.run", return_value=FakeCompleted(payload)) as run:
            result = self.client.list_tools("news")

        self.assertEqual(result, [])
        request = json.loads(run.call_args.kwargs["input"])
        self.assertEqual(request, {"mode": "list_tools", "server_type": "news"})

    def test_law_server_is_allowed_and_routed(self):
        payload = {"ok": True, "status_code": 200, "data": {"result": {"tools": []}}}
        with patch("subprocess.run", return_value=FakeCompleted(payload)) as run:
            result = self.client.list_tools("law")

        self.assertEqual(result, [])
        request = json.loads(run.call_args.kwargs["input"])
        self.assertEqual(request, {"mode": "list_tools", "server_type": "law"})

    def test_nonzero_bridge_exit_raises_mcp_error(self):
        failed = FakeCompleted(returncode=2, stderr="missing key")
        with patch("subprocess.run", return_value=failed):
            with self.assertRaisesRegex(MCPError, "missing key"):
                self.client.call_tool(
                    "stock", "get_stock_info", {"query": "同花顺"}
                )

    def test_bridge_reported_error_raises_mcp_error(self):
        failed = {"ok": False, "error": "HTTP Error: 401"}
        with patch("subprocess.run", return_value=FakeCompleted(failed)):
            with self.assertRaises(MCPError) as ctx:
                self.client.list_tools("stock")
        self.assertIn("401", str(ctx.exception))

    def test_invalid_bridge_json_raises_mcp_error(self):
        failed = FakeCompleted()
        failed.stdout = "not-json"
        with patch("subprocess.run", return_value=failed):
            with self.assertRaisesRegex(MCPError, "invalid MCP bridge output"):
                self.client.list_tools("stock")

    def test_timeout_is_wrapped_as_mcp_error(self):
        with patch(
            "subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd="node", timeout=1),
        ):
            with self.assertRaisesRegex(MCPError, "timed out"):
                self.client.list_tools("stock", timeout=1)
