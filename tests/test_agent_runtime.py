import json
import tempfile
import unittest
from pathlib import Path

from comps_agent import tools
from comps_agent.agent_runtime import AgentRuntime
from comps_agent.agent_session import AgentSessionStore


class ScriptedChat:
    def __init__(self, replies):
        self.replies = list(replies)
        self.requests = []

    def __call__(self, messages, tool_schemas, **kwargs):
        self.requests.append(
            {
                "messages": [dict(item) for item in messages],
                "tools": list(tool_schemas),
                "kwargs": kwargs,
            }
        )
        if not self.replies:
            raise AssertionError("scripted chat exhausted")
        return self.replies.pop(0)


class AgentRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = AgentSessionStore(Path(self.tmp.name))
        self.added = set()
        if tools.get("runtime_echo") is None:
            tools.register(
                tools.Tool(
                    name="runtime_echo",
                    title="Echo",
                    description="echo a value",
                    parameters={
                        "type": "object",
                        "properties": {"value": {"type": "string"}},
                        "required": ["value"],
                    },
                    handler=lambda value: {"value": value},
                )
            )
            self.added.add("runtime_echo")

    def tearDown(self):
        for name in self.added:
            tools.REGISTRY.pop(name, None)
        self.tmp.cleanup()

    @staticmethod
    def tool_reply(value="ok", call_id="c1"):
        return {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {
                        "name": "runtime_echo",
                        "arguments": json.dumps({"value": value}),
                    },
                }
            ],
        }

    def test_executes_tool_then_returns_final_answer(self):
        session = self.store.create()
        chat = ScriptedChat(
            [
                self.tool_reply("completed"),
                {"role": "assistant", "content": "全部完成"},
            ]
        )
        runtime = AgentRuntime(
            session,
            chat,
            allowed_tools={"runtime_echo"},
        )

        result = runtime.run("测试")

        self.assertEqual(result["answer"], "全部完成")
        self.assertEqual(result["tool_calls"], 1)
        self.assertIsNone(result["stopped_reason"])
        self.assertEqual(session.messages[-1]["content"], "全部完成")
        second_request = chat.requests[1]["messages"]
        tool_message = next(item for item in second_request if item["role"] == "tool")
        self.assertEqual(tool_message["tool_call_id"], "c1")
        self.assertIn("completed", tool_message["content"])

    def test_exceeds_limit_stops_tool_execution_and_requests_summary(self):
        session = self.store.create()
        chat = ScriptedChat(
            [
                self.tool_reply("one", "c1"),
                self.tool_reply("two", "c2"),
                {"role": "assistant", "content": "基于已有结果回答"},
            ]
        )
        runtime = AgentRuntime(
            session,
            chat,
            max_calls=2,
            allowed_tools={"runtime_echo"},
        )

        result = runtime.run("测试")

        self.assertEqual(result["tool_calls"], 2)
        self.assertEqual(result["stopped_reason"], "max_tool_calls")
        self.assertEqual(result["answer"], "基于已有结果回答")
        self.assertEqual(chat.requests[-1]["tools"], [])
        self.assertIn(
            "工具调用次数",
            chat.requests[-1]["messages"][-1]["content"],
        )

    def test_invalid_tool_arguments_are_reported_without_execution(self):
        session = self.store.create()
        bad = self.tool_reply()
        bad["tool_calls"][0]["function"]["arguments"] = "{"
        chat = ScriptedChat(
            [bad, {"role": "assistant", "content": "参数错误"}]
        )
        runtime = AgentRuntime(
            session,
            chat,
            allowed_tools={"runtime_echo"},
        )

        result = runtime.run("测试")

        self.assertEqual(result["tool_calls"], 1)
        tool_message = next(
            item for item in chat.requests[1]["messages"]
            if item["role"] == "tool"
        )
        self.assertIn("invalid tool arguments", tool_message["content"])

    def test_unregistered_tool_is_blocked_by_allowlist(self):
        session = self.store.create()
        reply = self.tool_reply()
        reply["tool_calls"][0]["function"]["name"] = "not_allowed"
        chat = ScriptedChat(
            [reply, {"role": "assistant", "content": "无法调用"}]
        )
        runtime = AgentRuntime(
            session,
            chat,
            allowed_tools={"runtime_echo"},
        )

        runtime.run("测试")

        tool_message = next(
            item for item in chat.requests[1]["messages"]
            if item["role"] == "tool"
        )
        self.assertIn("tool not allowed", tool_message["content"])

    def test_large_tool_result_is_truncated_and_saved(self):
        session = self.store.create()
        chat = ScriptedChat(
            [
                self.tool_reply("x" * 3000),
                {"role": "assistant", "content": "已查看完整数据"},
            ]
        )
        runtime = AgentRuntime(
            session,
            chat,
            allowed_tools={"runtime_echo"},
            result_limit=1000,
        )

        runtime.run("测试")

        tool_message = next(
            item for item in chat.requests[1]["messages"]
            if item["role"] == "tool"
        )
        payload = json.loads(tool_message["content"])
        self.assertTrue(payload["truncated_for_model"])
        artifact = session.root / payload["artifact_path"]
        self.assertTrue(artifact.is_file())
        self.assertGreater(artifact.stat().st_size, 3000)

    def test_terminal_report_skips_second_model_summary(self):
        report_tool = tools.Tool(
            name="terminal_report",
            title="Terminal report",
            description="returns a fixed report",
            parameters={"type": "object", "properties": {}},
            handler=lambda: {
                "final_answer_mode": "report",
                "report_markdown": "# 固定报告\n\n|公司|营收|\n|---|---:|\n|同花顺|10|",
                "artifacts": [
                    {"label": "Markdown 报告", "path": "reports/report.md"},
                ],
            },
        )
        tools.register(report_tool)
        self.added.add("terminal_report")
        session = self.store.create()
        reply = {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": "r1",
                    "type": "function",
                    "function": {"name": "terminal_report", "arguments": "{}"},
                }
            ],
        }
        chat = ScriptedChat([reply])
        runtime = AgentRuntime(
            session,
            chat,
            allowed_tools={"terminal_report"},
        )

        result = runtime.run("生成同行报告")

        self.assertEqual(result["answer"], "# 固定报告\n\n|公司|营收|\n|---|---:|\n|同花顺|10|")
        self.assertEqual(result["stopped_reason"], "report")
        self.assertEqual(len(chat.requests), 1)
        self.assertEqual(session.messages[-1]["artifacts"][0]["path"], "reports/report.md")

    def test_contract_review_injects_law_routing_instructions(self):
        session = self.store.create()
        chat = ScriptedChat(
            [{"role": "assistant", "content": "合同审查完成"}]
        )
        runtime = AgentRuntime(
            session,
            chat,
            allowed_tools={"runtime_echo"},
        )

        runtime.run("帮我审查这份合同的违约责任和争议解决条款")

        system_messages = [
            item["content"]
            for item in chat.requests[0]["messages"]
            if item["role"] == "system"
        ]
        route = "\n".join(system_messages)
        self.assertIn("合同审查", route)
        self.assertIn("legal_article_search", route)
        self.assertIn("case_search", route)
        self.assertIn("不得编造", route)

    def test_non_contract_question_does_not_inject_contract_route(self):
        session = self.store.create()
        chat = ScriptedChat(
            [{"role": "assistant", "content": "收入趋势已分析"}]
        )
        runtime = AgentRuntime(
            session,
            chat,
            allowed_tools={"runtime_echo"},
        )

        runtime.run("分析同花顺最近三年的收入趋势")

        system_messages = [
            item["content"]
            for item in chat.requests[0]["messages"]
            if item["role"] == "system"
        ]
        route = "\n".join(system_messages)
        self.assertNotIn("合同审查流程", route)

    def test_contract_attachment_routes_generic_review_question(self):
        session = self.store.create()
        chat = ScriptedChat(
            [{"role": "assistant", "content": "文件审查完成"}]
        )
        runtime = AgentRuntime(
            session,
            chat,
            allowed_tools={"runtime_echo"},
        )

        runtime.run(
            "帮我看看有没有遗漏",
            attachments=[{"name": "股权转让协议.pdf"}],
        )

        route = "\n".join(
            item["content"]
            for item in chat.requests[0]["messages"]
            if item["role"] == "system"
        )
        self.assertIn("合同审查流程", route)
