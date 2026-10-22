import json
import os
import unittest
from unittest.mock import patch

from comps_agent import llm


class FakeResponse:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return json.dumps(
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "tool_calls": [
                                {
                                    "id": "c1",
                                    "type": "function",
                                    "function": {
                                        "name": "get_stock_info",
                                        "arguments": '{"query":"同花顺"}',
                                    },
                                }
                            ],
                        }
                    }
                ]
            },
            ensure_ascii=False,
        ).encode()


class LlmToolCallTests(unittest.TestCase):
    def test_sends_tools_and_returns_tool_call_message(self):
        tool_schema = [
            {
                "type": "function",
                "function": {
                    "name": "get_stock_info",
                    "description": "company info",
                    "parameters": {
                        "type": "object",
                        "properties": {"query": {"type": "string"}},
                    },
                },
            }
        ]
        with patch.dict(
            os.environ, {"DEEPSEEK_API_KEY": "test"}, clear=False
        ), patch("urllib.request.urlopen", return_value=FakeResponse()) as call:
            message = llm.chat_with_tools(
                [{"role": "user", "content": "查同花顺"}], tool_schema
            )

        payload = json.loads(call.call_args.args[0].data)
        self.assertEqual(payload["tools"], tool_schema)
        self.assertEqual(payload["tool_choice"], "auto")
        self.assertEqual(
            message["tool_calls"][0]["function"]["name"], "get_stock_info"
        )

    def test_internal_scope_does_not_terminate_tool_calling(self):
        env = {
            "DEEPSEEK_API_KEY": "test",
            "DEEPSEEK_BASE_URL": "https://api.deepseek.com",
            "KB_BLOCK_INTERNAL_EGRESS": "1",
        }
        with patch.dict(os.environ, env, clear=False), patch(
            "urllib.request.urlopen", return_value=FakeResponse()
        ):
            message = llm.chat_with_tools(
                [{"role": "user", "content": "内部材料"}],
                [],
                scope="internal",
            )
        self.assertIn("tool_calls", message)

    def test_missing_api_key_returns_empty_message(self):
        with patch.dict(
            os.environ,
            {"DEEPSEEK_API_KEY": "", "OPENAI_API_KEY": ""},
            clear=False,
        ):
            message = llm.chat_with_tools(
                [{"role": "user", "content": "你好"}], []
            )
        self.assertEqual(message, {})
