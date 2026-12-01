import unittest

from comps_agent import tools
from comps_agent.mcp_tools import agent_tool_names, register_mcp_tools


class FakeClient:
    def __init__(self):
        self.calls = []

    def list_tools(self, server_type):
        if server_type == "law":
            return [
                {
                    "name": name,
                    "description": name,
                    "inputSchema": {
                        "type": "object",
                        "properties": {"query": {"type": "string"}},
                    },
                }
                for name in (
                    "case_search",
                    "case_browser",
                    "legal_article_search",
                    "law_content_visit",
                    "legal_practical_search",
                    "webpage_visit",
                )
            ]
        return [
            {
                "name": "get_stock_info",
                "description": "query company info",
                "inputSchema": {
                    "type": "object",
                    "properties": {"query": {"type": "string"}},
                    "required": ["query"],
                },
            },
            {
                "name": "search_stocks",
                "description": "select stocks",
                "inputSchema": {
                    "type": "object",
                    "properties": {"query": {"type": "string"}},
                    "required": ["query"],
                },
            },
        ]

    def call_tool(self, server_type, tool_name, params, timeout=60):
        self.calls.append((server_type, tool_name, params))
        return {"ok": True, "data": {"result": {"content": []}}}


class McpToolsTests(unittest.TestCase):
    def setUp(self):
        self.before = set(tools.REGISTRY)
        self.client = FakeClient()

    def tearDown(self):
        for name in set(tools.REGISTRY) - self.before:
            tools.REGISTRY.pop(name, None)

    def test_registers_schema_and_hides_server_type(self):
        count = register_mcp_tools(self.client, server_types=("stock",))

        self.assertEqual(count, 2)
        schema = tools.get("get_stock_info").schema()["function"]
        self.assertEqual(schema["parameters"]["required"], ["query"])

        out = tools.call("get_stock_info", query="同花顺")
        self.assertTrue(out["ok"])
        self.assertEqual(
            self.client.calls,
            [("stock", "get_stock_info", {"query": "同花顺"})],
        )

    def test_registration_is_idempotent(self):
        self.assertEqual(
            register_mcp_tools(self.client, server_types=("stock",)),
            2,
        )
        self.assertEqual(
            register_mcp_tools(self.client, server_types=("stock",)),
            0,
        )

    def test_agent_tool_names_include_mcp_and_local_research_tools(self):
        register_mcp_tools(self.client, server_types=("stock",))
        names = agent_tool_names()
        self.assertIn("get_stock_info", names)
        self.assertIn("read_document", names)
        self.assertIn("generate_comps_report", names)

    def test_law_tools_are_registered_and_route_to_law_server(self):
        count = register_mcp_tools(self.client, server_types=("law",))

        self.assertEqual(count, 6)
        self.assertIn("legal_article_search", agent_tool_names())
        out = tools.call(
            "legal_article_search",
            query="合同解除 法定情形",
        )
        self.assertTrue(out["ok"])
        self.assertEqual(
            self.client.calls,
            [
                (
                    "law",
                    "legal_article_search",
                    {"query": "合同解除 法定情形"},
                )
            ],
        )
