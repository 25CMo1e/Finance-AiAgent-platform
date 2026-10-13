"""数据边界测试：internal 级内容到公网模型的路径可控、可测。

注意：这里只验证"开关与拦截逻辑"，不发任何真实网络请求（urlopen 被打桩）。
"""

from __future__ import annotations

import os
import unittest
from unittest import mock

from comps_agent import llm

PUBLIC = {"DEEPSEEK_BASE_URL": "https://api.deepseek.com",
          "DEEPSEEK_API_KEY": "sk-test", "DEEPSEEK_MODEL": "deepseek-flash"}
PRIVATE = {**PUBLIC, "DEEPSEEK_BASE_URL": "http://10.20.30.40:8000/v1"}


class _Sentinel(Exception):
    """打桩用：说明"边界检查已通过，代码走到了真正的 HTTP 调用"。"""


def _call(scope: str) -> str:
    with mock.patch.object(llm.urllib.request, "urlopen",
                           side_effect=_Sentinel("reached http")):
        return llm._chat([{"role": "user", "content": "内部材料正文"}],  # noqa: SLF001
                         scope=scope)


class TestInternalEgressBoundary(unittest.TestCase):
    def test_default_behaviour_is_unchanged(self) -> None:
        """默认（不拦截）时行为与改造前一致：internal 调用照旧尝试发送。"""

        with mock.patch.dict(os.environ, PUBLIC):
            os.environ.pop("KB_BLOCK_INTERNAL_EGRESS", None)
            os.environ.pop("KB_LLM_ALLOW_INTERNAL", None)
            with self.assertRaises(_Sentinel):
                _call("internal")

    def test_block_switch_stops_public_endpoint(self) -> None:
        with mock.patch.dict(os.environ, {**PUBLIC, "KB_BLOCK_INTERNAL_EGRESS": "1"}):
            os.environ.pop("KB_LLM_ALLOW_INTERNAL", None)
            with self.assertRaises(RuntimeError) as ctx:
                _call("internal")
            self.assertIn("数据边界拦截", str(ctx.exception))

    def test_block_switch_allows_internal_endpoint(self) -> None:
        with mock.patch.dict(os.environ, {**PRIVATE, "KB_BLOCK_INTERNAL_EGRESS": "1"}):
            os.environ.pop("KB_LLM_ALLOW_INTERNAL", None)
            with self.assertRaises(_Sentinel):
                _call("internal")

    def test_explicit_approval_overrides_block(self) -> None:
        with mock.patch.dict(os.environ, {**PUBLIC, "KB_BLOCK_INTERNAL_EGRESS": "1",
                                          "KB_LLM_ALLOW_INTERNAL": "1"}):
            with self.assertRaises(_Sentinel):
                _call("internal")

    def test_public_scope_is_never_blocked(self) -> None:
        with mock.patch.dict(os.environ, {**PUBLIC, "KB_BLOCK_INTERNAL_EGRESS": "1"}):
            with self.assertRaises(_Sentinel):
                _call("public")

    def test_uploaded_materials_are_marked_internal(self) -> None:
        """上传材料走 interpret_documents，必须被标记 internal 才会被开关拦住。

        interpret_documents 本身会吞掉异常返回 {}，所以判据是"有没有真的去发请求"。
        """

        payload = "### 文件：内部材料.md\n目标公司：某某科技\n营业收入 12 亿元"
        with mock.patch.dict(os.environ, {**PUBLIC, "KB_BLOCK_INTERNAL_EGRESS": "0"}):
            with mock.patch.object(llm.urllib.request, "urlopen",
                                   side_effect=_Sentinel("reached http")) as free_call:
                self.assertEqual(llm.interpret_documents(payload), {})
            self.assertTrue(free_call.called, "拦截关闭时应沿用原有行为（确实尝试外发）")

        with mock.patch.dict(os.environ, {**PUBLIC, "KB_BLOCK_INTERNAL_EGRESS": "1"}):
            os.environ.pop("KB_LLM_ALLOW_INTERNAL", None)
            with mock.patch.object(llm.urllib.request, "urlopen",
                                   side_effect=_Sentinel("reached http")) as blocked:
                self.assertEqual(llm.interpret_documents(payload), {})
            blocked.assert_not_called()


if __name__ == "__main__":  # pragma: no cover
    unittest.main(verbosity=2)
