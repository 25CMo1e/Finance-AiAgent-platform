"""LangChain primitives for the financial research Agent.

The Agent graph itself is built with ``langchain.agents.create_agent``.  This
module keeps the platform-specific pieces that surround the graph:

* the existing tool registry is adapted to LangChain ``BaseTool`` objects;
* every tool call still goes through ``tools.call`` for the audit log, artifact
  persistence and model-facing truncation;
* a small middleware enforces the per-run tool budget and turns the peer-report
  tool into a terminal action;
* a ``BaseChatModel`` adapter lets the historical ``chat_fn(messages,
  tool_schemas)`` seam (used by tests and custom deployments) drive the same
  LangChain graph.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Callable, Sequence

from pydantic import Field

from langchain.agents import create_agent
from langchain.agents.middleware import AgentMiddleware, hook_config
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import BaseTool
from langchain_core.utils.function_calling import convert_to_openai_tool

from . import llm, tools


LIMIT_MESSAGE = (
    "工具调用次数已用完。请只基于已经取得的结果给出最终回答，"
    "并明确列出仍缺失的数据，不要继续调用工具。"
)


def _openai_message(message: BaseMessage) -> dict:
    """Convert a LangChain message into the dict format of the legacy client."""

    if isinstance(message, SystemMessage):
        return {"role": "system", "content": str(message.content or "")}
    if isinstance(message, HumanMessage):
        return {"role": "user", "content": str(message.content or "")}
    if isinstance(message, ToolMessage):
        return {
            "role": "tool",
            "tool_call_id": str(message.tool_call_id or ""),
            "name": str(message.name or ""),
            "content": str(message.content or ""),
        }
    if isinstance(message, AIMessage):
        payload: dict[str, Any] = {
            "role": "assistant",
            "content": str(message.content or ""),
        }
        if message.tool_calls:
            payload["tool_calls"] = [
                {
                    "id": str(call.get("id") or ""),
                    "type": "function",
                    "function": {
                        "name": str(call.get("name") or ""),
                        "arguments": json.dumps(
                            call.get("args") or {}, ensure_ascii=False
                        ),
                    },
                }
                for call in message.tool_calls
            ]
        return payload
    if isinstance(message, dict):
        return dict(message)
    return {"role": "user", "content": str(getattr(message, "content", message))}


def _ai_message(payload: Any) -> AIMessage:
    """Convert a legacy assistant reply into an ``AIMessage``.

    Malformed tool arguments are kept as metadata instead of being dropped: the
    middleware reports them back to the model exactly like the previous runtime.
    """

    if isinstance(payload, AIMessage):
        return payload
    if not isinstance(payload, dict) or not payload:
        raise RuntimeError("model returned an empty response")

    tool_calls = []
    invalid_arguments: dict[str, str] = {}
    for index, raw in enumerate(payload.get("tool_calls") or []):
        raw = raw or {}
        function = raw.get("function") or {}
        call_id = str(raw.get("id") or f"call_{index}")
        name = str(function.get("name") or raw.get("name") or "")
        raw_args = function.get("arguments", raw.get("args", {}))
        if isinstance(raw_args, str):
            try:
                args = json.loads(raw_args or "{}")
            except ValueError:
                args = {}
                invalid_arguments[call_id] = raw_args
        else:
            args = raw_args
        if not isinstance(args, dict):
            invalid_arguments[call_id] = json.dumps(args, ensure_ascii=False)
            args = {}
        tool_calls.append(
            {"name": name, "args": args, "id": call_id, "type": "tool_call"}
        )

    extra = {}
    if invalid_arguments:
        extra["invalid_tool_arguments"] = invalid_arguments
    return AIMessage(
        content=str(payload.get("content") or ""),
        tool_calls=tool_calls,
        additional_kwargs=extra,
    )


class CallableChatModel(BaseChatModel):
    """Adapt the legacy ``chat_fn`` seam to LangChain's model interface."""

    chat_fn: Callable[..., dict]
    bound_tool_schemas: list[dict] = Field(default_factory=list)
    scope: str = "public"

    @property
    def _llm_type(self) -> str:
        return "comps-callable-chat"

    def bind_tools(self, tools: Sequence[Any], **kwargs: Any) -> "CallableChatModel":
        schemas = [
            item if isinstance(item, dict) else convert_to_openai_tool(item)
            for item in tools
        ]
        return self.model_copy(update={"bound_tool_schemas": schemas})

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        reply = self.chat_fn(
            [_openai_message(item) for item in messages],
            list(self.bound_tool_schemas),
            scope=self.scope,
        )
        return ChatResult(
            generations=[ChatGeneration(message=_ai_message(reply))]
        )


class RegistryTool(BaseTool):
    """A LangChain tool backed by the project's auditable tool registry."""

    def _run(self, **kwargs: Any) -> str:
        return json.dumps(
            tools.call(self.name, **kwargs), ensure_ascii=False, default=str
        )


def build_tools(allowed_tools: set[str]) -> list[RegistryTool]:
    return [
        RegistryTool(
            name=tool.name,
            description=tool.description or tool.title or tool.name,
            args_schema=tool.parameters,
        )
        for tool in tools.all_tools()
        if tool.name in allowed_tools
    ]


class RuntimeMiddleware(AgentMiddleware):
    """Audit, budget and terminal-report behavior for one Agent run."""

    def __init__(
        self,
        *,
        session: Any,
        emit: Callable[[str, str], None],
        allowed_tools: set[str],
        max_calls: int,
        result_limit: int,
        unbound_model: BaseChatModel,
    ) -> None:
        super().__init__()
        self.session = session
        self.emit = emit
        self.allowed_tools = set(allowed_tools)
        self.max_calls = max_calls
        self.result_limit = result_limit
        self.unbound_model = unbound_model
        self.call_count = 0
        self.model_calls = 0
        self.limit_notice = False
        self.terminal: dict | None = None
        self.terminal_emitted = False

    @hook_config(can_jump_to=["end"])
    def before_model(self, state: dict, runtime: Any) -> dict | None:
        if self.terminal is not None and not self.terminal_emitted:
            self.terminal_emitted = True
            return {
                "messages": [
                    AIMessage(
                        content=self.terminal["answer"],
                        additional_kwargs={
                            "artifacts": self.terminal.get("artifacts") or []
                        },
                    )
                ],
                "jump_to": "end",
            }
        if (
            not self.limit_notice
            and self.model_calls > 0
            and self.call_count >= self.max_calls
        ):
            self.limit_notice = True
            self.emit("summary_started", "工具调用达到上限，整理已有结果")
            return {"messages": [SystemMessage(content=LIMIT_MESSAGE)]}
        return None

    def wrap_model_call(self, request: Any, handler: Callable) -> Any:
        self.model_calls += 1
        if self.limit_notice:
            # The bound model still carries the tool schemas; use the unbound
            # instance for the final, tool-free summary call.
            return handler(
                request.override(model=self.unbound_model, tools=[])
            )
        return handler(request)

    def wrap_tool_call(self, request: Any, handler: Callable) -> ToolMessage:
        call = request.tool_call or {}
        call_id = str(call.get("id") or "")
        name = str(call.get("name") or "")
        self.emit("tool_started", f"调用 {name or '未知工具'}")

        if self.terminal is not None:
            outcome = {"ok": False, "error": "skipped after terminal report"}
            return self._tool_message(call_id, name, outcome, artifact=None)

        if self.call_count >= self.max_calls:
            outcome = {"ok": False, "error": "tool call limit reached"}
            return self._tool_message(call_id, name, outcome, artifact=None)

        # Count every attempted call, including malformed or blocked ones, so
        # the budget matches the previous runtime's behavior.
        self.call_count += 1
        invalid = self._invalid_arguments(request, call_id)
        args = call.get("args")
        if invalid is not None or not isinstance(args, dict):
            outcome = {"ok": False, "error": "invalid tool arguments"}
            return self._tool_message(call_id, name, outcome, artifact=None)

        if name not in self.allowed_tools or tools.get(name) is None:
            outcome = {"ok": False, "error": f"tool not allowed: {name}"}
            return self._tool_message(call_id, name, outcome, artifact=None)

        outcome = tools.call(name, **args)
        artifact = self.session.save_artifact(
            "raw",
            "call-" + hashlib.sha256((call_id or name).encode()).hexdigest()[:16],
            {
                "call_id": call_id,
                "tool": name,
                "arguments": args,
                "outcome": outcome,
            },
        )
        message = self._tool_message(
            call_id, name, outcome, artifact=artifact
        )

        result = outcome.get("result") if outcome.get("ok") else None
        if (
            isinstance(result, dict)
            and result.get("final_answer_mode") == "report"
            and result.get("report_markdown")
        ):
            self.terminal = {
                "answer": str(result["report_markdown"]),
                "artifacts": list(result.get("artifacts") or []),
            }
            message.additional_kwargs["terminal_report"] = True

        self.emit(
            "tool_finished",
            f"{name}：{'完成' if outcome.get('ok') else outcome.get('error', '失败')}",
        )
        return message

    @staticmethod
    def _invalid_arguments(request: Any, call_id: str) -> str | None:
        messages = (getattr(request, "state", None) or {}).get("messages") or []
        if not messages:
            return None
        last = messages[-1]
        if not isinstance(last, AIMessage):
            return None
        invalid = (last.additional_kwargs or {}).get("invalid_tool_arguments") or {}
        if call_id in invalid:
            return str(invalid[call_id])
        for item in getattr(last, "invalid_tool_calls", None) or []:
            if str(item.get("id") or "") == call_id:
                return str(item.get("args") or "")
        return None

    def _tool_message(
        self,
        call_id: str,
        name: str,
        outcome: dict,
        artifact: Any = None,
    ) -> ToolMessage:
        payload = {
            "ok": bool(outcome.get("ok")),
            "tool": name,
            "result": outcome.get("result"),
            "error": outcome.get("error"),
        }
        if artifact is not None:
            payload["artifact_path"] = str(
                artifact.relative_to(self.session.root)
            )
        encoded = json.dumps(payload, ensure_ascii=False, default=str)
        if len(encoded) > self.result_limit:
            payload = {
                "ok": bool(outcome.get("ok")),
                "tool": name,
                "error": outcome.get("error"),
                "result_preview": encoded[: self.result_limit],
                "truncated_for_model": True,
                "artifact_path": payload.get("artifact_path"),
            }
        return ToolMessage(
            content=json.dumps(payload, ensure_ascii=False, default=str),
            tool_call_id=call_id or "unknown-call",
            name=name or "unknown",
        )


def build_model(chat_fn: Callable | None = None) -> BaseChatModel:
    """Return the LangChain model used by the Agent graph."""

    if chat_fn is not None:
        return CallableChatModel(chat_fn=chat_fn)

    cfg = llm._config()
    if not cfg["api_key"]:
        raise RuntimeError(
            "未配置服务器1 模型 Key（DEEPSEEK_API_KEY），无法启动 LangChain Agent。"
        )
    try:
        from langchain_openai import ChatOpenAI
    except ImportError as exc:  # pragma: no cover - deployment guard
        raise RuntimeError(
            "缺少 langchain-openai，请先安装 requirements.txt 中的依赖。"
        ) from exc
    return ChatOpenAI(
        model=cfg["model"],
        api_key=cfg["api_key"],
        base_url=cfg["base_url"],
        temperature=0.2,
        max_tokens=8000,
        timeout=180,
        max_retries=2,
    )


def build_agent_runtime(
    *,
    model: BaseChatModel,
    session: Any,
    emit: Callable[[str, str], None],
    allowed_tools: set[str],
    max_calls: int,
    result_limit: int,
):
    """Create the LangChain agent graph and its runtime middleware."""

    middleware = RuntimeMiddleware(
        session=session,
        emit=emit,
        allowed_tools=allowed_tools,
        max_calls=max_calls,
        result_limit=result_limit,
        unbound_model=model,
    )
    agent = create_agent(
        model=model,
        tools=build_tools(allowed_tools),
        middleware=[middleware],
    )
    return agent, middleware
