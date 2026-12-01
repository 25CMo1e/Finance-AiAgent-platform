"""OpenAI-compatible narrative layer backed by the internal Server 1 gateway.

The deterministic engine computes every number, table and chart. This module
only uses a model for the parts that genuinely require reasoning/writing: the
conclusion summary, per-section analysis, bear-case counterarguments and the
final integrated judgement.

Configuration is read from the environment. The historical ``DEEPSEEK_*`` names
are kept for compatibility, but both default endpoint and model are internal:
    DEEPSEEK_API_KEY      (required; Server 1 API key)
    DEEPSEEK_BASE_URL     (default http://10.128.67.9:30031/v1)
    DEEPSEEK_MODEL        (default Qwen3.8-Flash-Next-bQzB)
    KB_LLM_MODEL          (default Qwen3.8-Flash-Next-bQzB; KB Q&A only)

Only the standard library is used, so there is no hard dependency on any SDK.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse


def _load_dotenv(path: str = ".env") -> None:
    """Load a minimal .env file without overwriting existing env vars."""

    p = Path(path)
    if not p.exists():
        # Allow launching from any working directory (e.g. the GUI script is
        # invoked by absolute path): fall back to the project root.
        fallback = Path(__file__).resolve().parent.parent / path
        if fallback.exists():
            p = fallback
    if not p.exists():
        return
    for raw in p.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        # DEEPSEEK_* 是模型配置；KB_* 是知识库/数据边界配置（见 embedding.py）；
        # COMPS_* 是本机运行配置（COMPS_GUI_TOKEN 固定访问口令）。漏掉 COMPS_*
        # 会让"口令写进 .env 就不再变"失效——每次重启都会换成新口令。
        if (key.startswith("DEEPSEEK_") or key.startswith("KB_")
                or key.startswith("COMPS_")
                or key == "IFIND_MCP_SKILL_DIR"):
            os.environ.setdefault(key, value)


def _flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name, "")
    if raw == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on", "y")


def _is_private_endpoint(base_url: str) -> bool:
    """内网/本机端点：把这些地址当"可以放 internal 内容"的目标。"""

    host = (urlparse(base_url).hostname or "").lower()
    if not host:
        return False
    if host in ("localhost", "127.0.0.1", "::1") or host.endswith(".local"):
        return True
    if host.endswith((".internal", ".corp", ".lan", ".localdomain")):
        return True
    if host.startswith("100."):
        # 100.64.0.0/10：运营商 CGNAT 段，Tailscale / ZeroTier 这类组网也用这段。
        # 它「非全局」但 Python 的 is_private 不认，所以这里显式放行。
        try:
            second = int(host.split(".")[1])
        except (IndexError, ValueError):
            return False
        return 64 <= second <= 127
    if host.startswith("10.") or host.startswith("192.168.") or host.startswith("172."):
        if host.startswith("172."):
            try:
                second = int(host.split(".")[1])
            except (IndexError, ValueError):
                return False
            return 16 <= second <= 31
        return True
    return False


def internal_egress_allowed(base_url: str) -> tuple[bool, str]:
    """internal 级内容能否发到 ``base_url``。

    默认行为与改造前一致（不拦截）。设置 ``KB_BLOCK_INTERNAL_EGRESS=1`` 后：
    公网端点拒绝、内网/本机端点放行；``KB_LLM_ALLOW_INTERNAL=1`` 是显式人工批准
    的例外（例如法务已同意某批材料外发）。
    """

    if _flag("KB_LLM_ALLOW_INTERNAL"):
        return True, "已显式批准（KB_LLM_ALLOW_INTERNAL=1）"
    if not _flag("KB_BLOCK_INTERNAL_EGRESS"):
        return True, "未启用数据边界拦截（KB_BLOCK_INTERNAL_EGRESS=0，沿用原有行为）"
    if _is_private_endpoint(base_url):
        return True, "内网/本机端点"
    return False, "公网模型端点"


def _config() -> dict:
    _load_dotenv()
    default_base_url = "http://10.128.67.9:30031/v1"
    default_model = "Qwen3.8-Flash-Next-bQzB"
    return {
        "api_key": os.environ.get("DEEPSEEK_API_KEY"),
        "base_url": os.environ.get("DEEPSEEK_BASE_URL", default_base_url).rstrip("/"),
        "model": os.environ.get("DEEPSEEK_MODEL", default_model),
        # 知识库问答需要正文输出。推理型模型的输出额度可能全部被
        # reasoning_content 消耗，导致 content 恒为空。KB 用独立配置，
        # 不影响 Agent 侧仍可选择其他模型。
        "kb_model": os.environ.get("KB_LLM_MODEL", default_model),
    }


def available() -> bool:
    return bool(_config()["api_key"])


def kb_model_name() -> str:
    """知识库问答实际使用的模型名（供界面与审计展示）。"""

    return _config()["kb_model"]


def _chat_message(
    messages: list[dict],
    temperature: float = 0.2,
    max_tokens: int = 8000,
    scope: str = "public",
    tools: list[dict] | None = None,
    enforce_scope: bool = True,
    model: str | None = None,
) -> dict:
    """Call the configured chat endpoint and return the assistant message."""
    cfg = _config()
    if not cfg["api_key"]:
        return {}
    if scope == "internal" and enforce_scope:
        allowed, why = internal_egress_allowed(cfg["base_url"])
        if not allowed:
            raise RuntimeError(
                f"数据边界拦截：internal 级内容不得发送到{why}（{cfg['base_url']}）。"
                "请改用内网模型端点，或经批准后设置 KB_LLM_ALLOW_INTERNAL=1。"
            )
    url = f"{cfg['base_url']}/chat/completions"
    payload = {
        "model": model or cfg["model"],
        "messages": messages,
        "temperature": temperature,
        "stream": False,
    }
    if max_tokens:
        payload["max_tokens"] = max_tokens
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    body = json.dumps(payload).encode("utf-8")

    # Several colleagues can be running jobs at once, so retry the transient
    # failures (rate limit / gateway hiccups) instead of failing the job.
    last_exc: Exception | None = None
    for attempt in range(3):
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {cfg['api_key']}",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=180) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            return data["choices"][0]["message"]
        except urllib.error.HTTPError as exc:
            last_exc = exc
            if exc.code in (429, 500, 502, 503, 504) and attempt < 2:
                time.sleep(2.0 * (attempt + 1))
                continue
            raise
        except urllib.error.URLError as exc:
            last_exc = exc
            if attempt < 2:
                time.sleep(2.0 * (attempt + 1))
                continue
            raise
    raise last_exc  # type: ignore[misc]


def _chat(messages: list[dict], temperature: float = 0.2, max_tokens: int = 8000,
          scope: str = "public", model: str | None = None) -> str:
    """Legacy text-only model entry with the existing deployment boundary."""

    message = _chat_message(
        messages,
        temperature=temperature,
        max_tokens=max_tokens,
        scope=scope,
        enforce_scope=True,
        model=model,
    )
    content = str(message.get("content") or "")
    if not content.strip() and str(message.get("reasoning_content") or "").strip():
        raise RuntimeError(
            "模型只返回了推理内容，正文为空；知识库问答请将 KB_LLM_MODEL "
            "配置为会输出正文的模型（服务器1 当前为 Qwen3.8-Flash-Next-bQzB）。"
        )
    return content


def chat_with_tools(
    messages: list[dict],
    tools: list[dict],
    temperature: float = 0.2,
    max_tokens: int = 8000,
    scope: str = "public",
) -> dict:
    """Legacy OpenAI-compatible tool-calling entry.

    The financial Agent now runs through LangChain
    (``comps_agent.langchain_runtime``).  This function is kept for callers and
    tests that still use the dict-based transport directly; ``scope`` remains
    recorded for audit/display but does not terminate a request solely because
    it contains internal material.
    """

    return _chat_message(
        messages,
        temperature=temperature,
        max_tokens=max_tokens,
        scope=scope,
        tools=tools,
        enforce_scope=False,
    )


def parse_request(prompt: str) -> dict:
    """Best-effort structured extraction of the user's comps request."""

    sys = (
        "你是一个投行估值任务解析器。从用户输入中抽取 JSON："
        '{"ticker","theme","metrics","peer_types"}。'
        "ticker 为目标公司代码，theme 为赛道描述，metrics 为关注的估值指标列表，"
        "peer_types 为可比公司类型列表。只输出 JSON，不要输出任何解释。"
    )
    try:
        text = _chat(
            [
                {"role": "system", "content": sys},
                {"role": "user", "content": prompt},
            ],
            temperature=0,
        )
        return json.loads(text)
    except Exception:
        return {}


def _json_from_text(text: str) -> dict:
    """Robustly pull the first JSON object out of an LLM response."""

    if not text:
        return {}
    text = text.strip()
    # Strip markdown code fences if present.
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return {}
    try:
        return json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return {}


# --------------------------------------------------------------------------- #
# Target-driven planning (which company, which peers)
# --------------------------------------------------------------------------- #

_PLAN_SYS = """你是投行可比公司分析（comps）的选题解析器。请从用户需求中抽取结构化计划，输出 JSON：
{"target":{"name":"","ticker":null,"listed":null,"market":""},
 "peers":[{"name":"","ticker":null,"listed":null,"note":""}],
 "sector":"","focus":[""]}
规则：
1) target 必须是用户真正想分析的那家公司（不要替换成别的公司）；name 用常用名，ticker 只在你有把握时填美股代码，否则 null；listed 未知填 null。
2) peers 给 3-6 家最可比的公司，优先与 target 同赛道、同商业模式、体量相近的公开上市公司；可以包含 1 家未上市的重要对手，并在 note 里注明「未上市」。
3) ticker 不确定就填 null，绝不要编造代码。
4) sector 用简短中文赛道描述；focus 是用户关注的指标（如 EV/Revenue、Rule of 40）。
只输出 JSON，不要任何解释。"""


def parse_plan(prompt: str) -> dict:
    """Extract {target, peers, sector, focus} from the request (LLM only)."""

    if not available():
        return {}
    try:
        text = _chat(
            [
                {"role": "system", "content": _PLAN_SYS},
                {"role": "user", "content": prompt},
            ],
            temperature=0,
        )
        return _json_from_text(text)
    except Exception:
        return {}


_PROFILE_SYS = """你是公司资料与财务数据抽取器。根据搜索结果判断目标公司的情况，输出 JSON：
{"name":"","listed":true/false/null,"ticker":null,"market":"US/CN/HK/其他/未上市/未知",
 "business":"一句话主营业务","founded":"","headcount":"","valuation_b":null,"revenue_b":null,
 "growth_pct":null,"gross_margin_pct":null,"op_margin_pct":null,
 "last_round":"最新融资轮次与投资方","funding_note":"估值口径说明","confidence":"high/medium/low","note":""}
说明：
1) valuation_b 为最新估值或市值（十亿美元），revenue_b 为最新年度或 LTM 收入（十亿美元）；
   growth_pct / gross_margin_pct / op_margin_pct 为百分比数字（如 35 表示 35%）。
2) 优先采信公司公告、招股书、财报、权威媒体；第三方估算或传闻要在 note 注明并把 confidence 降到 low。
3) business / founded / headcount / last_round 允许定性描述，只要搜索结果里提到就填。
4) 财务字段没有明确证据时一律 null，绝不要编造数字。只输出 JSON。"""


_PROFILE_QUERIES_BASIC = [
    "{name} 公司 融资 估值 营收",
    "{name} 上市 股票代码 市值",
    "{name} 市值 市盈率 东方财富",
    "{name} 年报 营业收入 净利润",
]

_PROFILE_QUERIES_DEEP = [
    "{name} 融资 轮次 投资方 估值 亿元",
    "{name} 营业收入 规模 亿元 增长",
    "{name} 官网 产品 客户 简介",
    "{name} 工商信息 注册资本 成立时间",
    "{name} 新闻 报道 2025 2026",
]


def extract_company_profile(
    name: str,
    search_fn,
    sector: str = "",
    deep: bool = False,
    ticker: str | None = None,
) -> dict:
    """Best-effort profile extraction from supplied research snippets.

    ``deep=True`` widens the query set (funding rounds, revenue, registry info,
    news) - used when the first pass came back empty, which is the normal case
    for small private companies. The returned dict also carries ``queries`` and
    ``sources`` so the report can show exactly what was searched and found.
    """

    if not available() or not name:
        return {}

    templates = list(_PROFILE_QUERIES_BASIC) + (list(_PROFILE_QUERIES_DEEP) if deep else [])
    queries = [t.format(name=name) for t in templates]
    if sector:
        queries.append(f"{name} {sector} 营收 估值")
    if ticker:
        queries.append(f"{name} {ticker} 市值 财报")

    parts: list[str] = []
    sources: list[dict] = []
    for q in queries:
        try:
            results = search_fn(q) or []
        except Exception as exc:  # noqa: BLE001
            parts.append(f"### {q}\n(搜索失败: {exc})")
            continue
        parts.append(f"### {q}\n" + _render_results(results))
        for r in results[:2]:
            url = r.get("url") or ""
            title = r.get("title") or ""
            if url and all(s.get("url") != url for s in sources):
                sources.append({"title": title, "url": url})

    try:
        text = _chat(
            [
                {"role": "system", "content": _PROFILE_SYS},
                {
                    "role": "user",
                    "content": (
                        f"目标公司：{name}\n赛道：{sector or '未知'}\n\n"
                        + "\n\n".join(parts)
                    ),
                },
            ],
            temperature=0,
        )
        data = _json_from_text(text)
    except Exception:
        data = {}
    if not data:
        return {}
    data.setdefault("name", name)
    data["queries"] = queries
    data["sources"] = sources[:8]
    return data


_PEERS_SYS = """你是投行研究员。根据搜索结果，为给出的目标公司推荐可比公司（comps peers），输出 JSON：
{"peers":[{"name":"","ticker":null,"listed":null,"note":""}]}
要求：3-6 家；优先同赛道、同商业模式、体量相近的公开上市公司；ticker 不确定填 null；
未上市公司允许 1 家并在 note 注明；note 用一句话说明为什么可比。只输出 JSON。"""


_DOCS_SYS = """你是投行尽调资料解读助手。用户会给你一批「目标公司自己提供的材料」
（公司介绍、业务说明、融资材料、财务摘要、行业材料等）。请通读并抽取结构化信息，输出 JSON：
{"target":{"name":"","ticker":null,"listed":null,"market":"","business":"","founded":"",
 "headcount":"","valuation_b":null,"revenue_b":null,"growth_pct":null,"gross_margin_pct":null,
 "op_margin_pct":null,"last_round":"","customers":"","key_points":[""]},
 "companies":[{"name":"","ticker":null,"listed":null,"relation":"","note":"",
 "revenue_b":null,"valuation_b":null,"growth_pct":null,"gross_margin_pct":null,"headquarters":""}],
 "summary":"","key_points":[""],"files":[{"name":"","kind":"","key_points":[""]}]}
规则：
1) target 是材料里被介绍的主角公司（通常就是目标公司）；key_points 用 3-6 条中文短句概括它最重要的
   事实（业务、规模、增长、客户、融资、竞争优势等），每条尽量注明来自哪个文件。
2) companies 是材料里提到的「同行业 / 同赛道的其他公司」——包括竞品、可比公司、上下游、被点名的客户与
   供应商。relation 用「同业/竞品/客户/供应商/上下游/其他」之一；note 用一句话说明材料里怎么写它的，
   并注明来自哪个文件。没有提到的公司不要编。
3) files 逐个文件给出该文件的关键信息摘要（name 与输入的文件名一致）。
4) 只依据材料本身，不要用你已有的外部知识补充；材料没写的字段一律 null 或空字符串。
5) 金额单位统一为「十亿美元」（如 12.5 表示 125 亿美元）。若材料用人民币，请按 1 美元≈7.2 元人民币
   折算后再填（如 3.2 亿元人民币 ≈ 0.044 十亿美元），并在 key_points / note 里注明「按 1:7.2 折算」；
   港币按 1 美元≈7.8 港元折算。百分比用数字（35 表示 35%）。
6) summary 用 3-5 句中文概括这批材料整体讲了什么（目标公司是谁、做什么、规模如何、提到哪些同业）。
只输出 JSON，不要任何解释。"""


def interpret_documents(payload: str, target_hint: str = "", sector: str = "") -> dict:
    """Read target-provided material and extract target + same-industry facts.

    ``payload`` is the concatenation produced by
    :func:`comps_agent.documents.build_payload`, i.e. one ``### 文件：name``
    block per readable file. The model is told to return only what the files
    actually say, so first-party material never gets mixed with outside guesses.
    """

    if not available() or not (payload or "").strip():
        return {}
    context = []
    if target_hint:
        context.append(f"需求中提到的目标公司：{target_hint}")
    if sector:
        context.append(f"需求中的赛道：{sector}")
    user = ("\n".join(context) + "\n\n" if context else "") + "以下是目标公司提供的材料：\n\n" + payload
    try:
        text = _chat(
            [
                {"role": "system", "content": _DOCS_SYS},
                {"role": "user", "content": user},
            ],
            temperature=0,
            max_tokens=8000,
            scope="internal",  # 这里送出去的是上传材料正文 → internal 级
        )
        return _json_from_text(text)
    except Exception:
        return {}


_KB_SYS = """你是公司内部知识库的分析助手。回答必须**完全依据**用户给出的【参考资料】：

1. 只用参考资料里的信息，不得使用你的预训练知识，不得推测、不得编造；
2. 每条事实、判断和分析后面用 [1][2] 标注来源（编号与参考资料一致）；
3. 如果参考资料里没有足够信息，直接说明"知识库中没有找到相关内容"，并指出还缺什么资料；
4. 数字、比例、日期、公司名、编号必须与资料逐字一致；需要计算时使用【系统计算的对比数据】，不要重新计算；
5. 【系统计算的对比数据】本身不是引文，不得写成 [系统计算的对比数据]；引用来源使用表格「来源」列中的 [n]；
6. 参考资料可能是为分析筛选出的关键行，不代表原表中只有这些项目；未列示某项时写「本次对比未列示」，不得写「资料缺少」或「知识库没有」，缺失判断以「覆盖情况」为准；
7. 金额/余额列中的横线 `-`、`—`、`–` 是原表对**零值**的写法，按 0 处理。空白、`/`、`N/A`、`不适用` 以及系统表中的「缺失（非0）」才是**缺失值，不是0**；不得把缺失值当作0，不得据此求和、计算变化或变化率、画图，也不得下「无余额/为零」的结论。原文明确写 `0`、`0.0` 或 `0.00` 时也作为零值；
8. 用中文 Markdown 输出，固定使用以下三个二级标题：
   ## 结论
   ## 关键分析
   ## 关注点
9. 「结论」给出 2-4 条最重要判断；「关键分析」解释变化、差异和驱动因素，但只有资料明确支持时才写原因；
10. 「关注点」列出数据口径、期间可比性、缺失项、异常波动或后续核查事项，不得把未经资料证明的风险写成事实；
11. 不要输出对比表格或图表，系统会在正文后追加；不要复述整段原文。
只输出回答本身，不要输出 JSON，也不要解释你的规则。"""


class ModelEmptyResponse(RuntimeError):
    """模型结束但正文为空（常见于推理模型耗尽输出额度）。"""


def _kb_messages(question: str, context: str, calculated: str = "") -> list[dict]:
    user = f"【参考资料】\n{context}"
    if (calculated or "").strip():
        user += f"\n\n【系统计算的对比数据】\n{calculated.strip()}"
    user += f"\n\n【问题】\n{question}"
    return [
        {"role": "system", "content": _KB_SYS},
        {"role": "user", "content": user},
    ]


def answer_from_context(question: str, context: str, temperature: float = 0.1,
                        max_tokens: int = 6000, *, calculated: str = "") -> str:
    """基于检索到的资料回答问题。

    这里送出去的是**知识库正文**，属于 ``internal``：因此走 ``scope="internal"``，
    受 ``KB_BLOCK_INTERNAL_EGRESS`` 约束——开启后若模型端点是公网地址会直接抛错，
    不会"先发出去再让模型忽略"。调用方需自行处理该异常并降级为只返回原文片段。
    """

    if not available() or not (context or "").strip():
        return ""
    return _chat(
        _kb_messages(question, context, calculated),
        temperature=temperature,
        max_tokens=max_tokens,
        scope="internal",
        model=kb_model_name(),
    )


def _chat_stream(
    messages: list[dict],
    temperature: float = 0.2,
    max_tokens: int = 8000,
    scope: str = "public",
    model: str | None = None,
    meta: dict | None = None,
):
    """Yield assistant text deltas from an OpenAI-compatible SSE endpoint.

    ``reasoning_content`` is deliberately ignored: it is not part of the answer
    and must never be rendered to the user. If the stream ends with no visible
    content, raise instead of silently returning an empty answer.
    """

    cfg = _config()
    if not cfg["api_key"]:
        return
    if scope == "internal":
        allowed, why = internal_egress_allowed(cfg["base_url"])
        if not allowed:
            raise RuntimeError(
                f"数据边界拦截：internal 级内容不得发送到{why}（{cfg['base_url']}）。"
                "请改用内网模型端点，或经批准后设置 KB_LLM_ALLOW_INTERNAL=1。"
            )
    selected_model = model or cfg["model"]
    payload = {
        "model": selected_model,
        "messages": messages,
        "temperature": temperature,
        "stream": True,
    }
    if max_tokens:
        payload["max_tokens"] = max_tokens
    body = json.dumps(payload).encode("utf-8")
    url = f"{cfg['base_url']}/chat/completions"

    last_exc: Exception | None = None
    for attempt in range(3):
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "Accept": "text/event-stream",
                "Authorization": f"Bearer {cfg['api_key']}",
            },
        )
        emitted = False
        try:
            with urllib.request.urlopen(req, timeout=180) as resp:
                content_chars = 0
                reasoning_chars = 0
                finish_reason = ""
                for raw in resp:
                    line = raw.decode("utf-8", "replace").strip()
                    if not line.startswith("data:"):
                        continue
                    chunk = line[5:].strip()
                    if not chunk:
                        continue
                    if chunk == "[DONE]":
                        break
                    try:
                        event = json.loads(chunk)
                    except json.JSONDecodeError:
                        continue
                    choices = event.get("choices") or []
                    if not choices:
                        continue
                    choice = choices[0]
                    delta = choice.get("delta") or {}
                    reasoning = str(delta.get("reasoning_content") or "")
                    reasoning_chars += len(reasoning)
                    text = str(delta.get("content") or "")
                    if text:
                        content_chars += len(text)
                        emitted = True
                        yield text
                    if choice.get("finish_reason"):
                        finish_reason = str(choice["finish_reason"])
            if meta is not None:
                meta.update({
                    "model": selected_model,
                    "content_chars": content_chars,
                    "reasoning_chars": reasoning_chars,
                    "finish_reason": finish_reason,
                })
            if content_chars == 0:
                detail = (
                    f"（推理内容 {reasoning_chars} 字符）" if reasoning_chars else ""
                )
                raise ModelEmptyResponse(
                    "模型没有返回正文" + detail
                    + "；知识库问答请将 KB_LLM_MODEL 配置为会输出正文的模型"
                    "（服务器1 当前为 Qwen3.8-Flash-Next-bQzB）。"
                )
            return
        except urllib.error.HTTPError as exc:
            last_exc = exc
            if (not emitted and exc.code in (429, 500, 502, 503, 504)
                    and attempt < 2):
                time.sleep(2.0 * (attempt + 1))
                continue
            raise
        except urllib.error.URLError as exc:
            last_exc = exc
            if not emitted and attempt < 2:
                time.sleep(2.0 * (attempt + 1))
                continue
            raise
    raise last_exc  # type: ignore[misc]


def answer_from_context_stream(question: str, context: str,
                               temperature: float = 0.1,
                               max_tokens: int = 6000, *,
                               calculated: str = "",
                               meta: dict | None = None):
    """知识库问答的流式版本：只产出正文增量，不产出 reasoning。"""

    if not available() or not (context or "").strip():
        return
    yield from _chat_stream(
        _kb_messages(question, context, calculated),
        temperature=temperature,
        max_tokens=max_tokens,
        scope="internal",
        model=kb_model_name(),
        meta=meta,
    )


def extract_peers(target_name: str, sector: str, search_fn, max_peers: int = 6) -> list[dict]:
    """Propose a comparable set for an arbitrary target via search + model."""

    if not available() or not target_name:
        return []
    queries = [
        f"{target_name} 同行 竞争对手 可比公司",
        f"{target_name} competitors comparable companies",
    ]
    if sector:
        queries.append(f"{sector} 上市公司 龙头 估值")
    parts = []
    for q in queries:
        try:
            parts.append(f"### {q}\n" + _render_results(search_fn(q)))
        except Exception as exc:
            parts.append(f"### {q}\n(搜索失败: {exc})")
    try:
        text = _chat(
            [
                {"role": "system", "content": _PEERS_SYS},
                {"role": "user",
                 "content": f"目标公司：{target_name}\n赛道：{sector or '未知'}\n\n" + "\n\n".join(parts)},
            ],
            temperature=0,
        )
        data = _json_from_text(text)
        peers = data.get("peers") or []
        return [p for p in peers if isinstance(p, dict)][:max_peers]
    except Exception:
        return []


_ANCHORS_SYS = """你是并购与私募融资数据抽取器。根据搜索结果，为该赛道抽取估值锚点，输出 JSON：
{"anchors":[{"label":"","business":"","value":"","multiple":null,"revenue":"","growth":"","deal":""}]}
说明：label 如「XX 被 YY 收购」「ZZ 一级市场融资」；multiple 是 EV/收入倍数（数字，没有证据填 null）；
value/revenue/growth 用简短中文描述。搜索结果里没有证据的不要编造，宁缺勿滥。只输出 JSON。"""


def extract_sector_anchors(target_name: str, sector: str, search_fn) -> list[dict]:
    """Private-round / M&A valuation anchors for the target's sector."""

    if not available() or not (target_name or sector):
        return []
    queries = [
        f"{sector or target_name} 并购 交易 估值 倍数",
        f"{sector or target_name} 一级市场 融资 估值",
    ]
    parts = []
    for q in queries:
        try:
            parts.append(f"### {q}\n" + _render_results(search_fn(q)))
        except Exception as exc:
            parts.append(f"### {q}\n(搜索失败: {exc})")
    try:
        text = _chat(
            [
                {"role": "system", "content": _ANCHORS_SYS},
                {"role": "user",
                 "content": f"目标公司：{target_name}\n赛道：{sector or '未知'}\n\n" + "\n\n".join(parts)},
            ],
            temperature=0,
        )
        data = _json_from_text(text)
        anchors = data.get("anchors") or []
        return [a for a in anchors if isinstance(a, dict)]
    except Exception:
        return []


def extract_market_data(tickers: list[str], search_fn) -> dict:
    """Use web search + the model to extract market data for each ticker.

    ``search_fn(query)`` must return a list of {title, url, snippet}. The model
    is asked to return ``null`` for anything it cannot verify, which keeps the
    deterministic numbers authoritative and the market data honest.
    """

    snippets: dict[str, str] = {}
    for t in tickers:
        try:
            q1 = f"{t} stock market cap enterprise value price"
            q2 = f"{t} non-GAAP operating margin latest quarter"
            s1 = search_fn(q1)
            s2 = search_fn(q2)
            snippets[t] = (
                f"### {t}\n" + _render_results(s1) + "\n" + _render_results(s2)
            )
        except Exception as exc:
            snippets[t] = f"### {t}\n(搜索失败: {exc})"

    sys = (
        "你是一个金融数据抽取器。根据每个代码下面的搜索结果，抽取市场数据，"
        "输出一个 JSON 对象，key 为大写 ticker，value 为："
        '{"market_cap_b","ev_b","non_gaap_op_margin","price"}。'
        "market_cap_b 和 ev_b 单位是十亿美元（保留 1 位小数），non_gaap_op_margin 是"
        "最新单季 Non-GAAP 营业利润率（百分比数字，如 15.3 表示 15.3%），price 是股价。"
        "凡搜索结果里没有明确证据的字段，一律用 null，绝不要编造。只输出 JSON。"
    )
    user = "以下是搜索结果：\n\n" + "\n\n".join(snippets.values())
    try:
        text = _chat(
            [
                {"role": "system", "content": sys},
                {"role": "user", "content": user},
            ],
            temperature=0,
        )
        return _json_from_text(text)
    except Exception:
        return {}


def extract_op_margins(
    tickers: list[str],
    names: dict[str, str],
    search_fn,
) -> dict:
    """Extract latest-quarter Non-GAAP operating margins via search + model."""

    snippets: dict[str, str] = {}
    for t in tickers:
        name = names.get(t, t)
        try:
            q = (
                f"{name} {t} non-GAAP operating margin "
                "latest quarter earnings results"
            )
            snippets[t] = f"### {t}\n" + _render_results(search_fn(q))
        except Exception as exc:
            snippets[t] = f"### {t}\n(搜索失败: {exc})"

    sys = (
        "你是一个财务指标抽取器。根据每个代码下的搜索结果，抽取「最新单季 Non-GAAP "
        "营业利润率」。输出 JSON，key 为大写 ticker，value 为对象 "
        '{"non_gaap_op_margin": number}，number 是百分比数字（如 15.3 表示 15.3%）。'
        "搜索结果里没有明确数字的，用 null，绝不要编造。只输出 JSON。"
    )
    user = "\n\n".join(snippets.values())
    try:
        text = _chat(
            [
                {"role": "system", "content": sys},
                {"role": "user", "content": user},
            ],
            temperature=0,
        )
        return _json_from_text(text)
    except Exception:
        return {}


def extract_op_margin_from_text(ticker: str, text: str) -> float | None:
    """Extract latest-quarter Non-GAAP operating margin from a press release."""

    sys = """你是一个财务指标抽取器。从下面的财报新闻稿中提取该公司「最新单季 Non-GAAP 营业利润率」。
输出 JSON 对象 {"non_gaap_op_margin": number}，number 是百分比数字（如 15.3 表示 15.3%）。
优先使用文中明确标注的 Non-GAAP operating margin / non-GAAP income from operations margin。
如果文中只给了「Non-GAAP 营业利润/经营利润」的绝对金额和同期营收，可以用 金额 ÷ 营收 算出百分比；
不要使用 GAAP 营业利润率。确实没有数据时输出 {"non_gaap_op_margin": null}。只输出 JSON，不要解释。"""
    user = f"公司：{ticker}\n\n新闻稿（前 40000 字符）：\n{text[:40000]}"
    try:
        out = _chat(
            [
                {"role": "system", "content": sys},
                {"role": "user", "content": user},
            ],
            temperature=0,
        )
        data = _json_from_text(out)
        v = data.get("non_gaap_op_margin")
        return float(v) if v is not None else None
    except Exception:
        return None


def extract_anchors(target: str, search_fn) -> dict:
    """Extract private / M&A valuation anchors for the comps report."""

    queries = [
        "Databricks latest funding round valuation annualized revenue 2026",
        "IBM Confluent acquisition price 2026",
        "Salesforce Informatica acquisition price 2025",
    ]
    parts = []
    for q in queries:
        try:
            parts.append("### " + q + "\n" + _render_results(search_fn(q)))
        except Exception as exc:
            parts.append(f"### {q}\n(搜索失败: {exc})")

    sys = (
        "你是一个并购与私募融资数据抽取器。根据搜索结果抽取三组估值锚点，输出 JSON："
        '{"databricks":{"valuation_b":number,"revenue_run_rate_b":number,'
        '"growth_pct":number},"confluent":{"deal_value_b":number,"multiple":number,'
        '"growth_pct":number},"informatica":{"deal_value_b":number,"multiple":number,'
        '"growth_pct":number}}。没有证据的字段用 null。只输出 JSON。'
    )
    user = "目标公司：" + target + "\n\n" + "\n\n".join(parts)
    try:
        text = _chat(
            [
                {"role": "system", "content": sys},
                {"role": "user", "content": user},
            ],
            temperature=0,
        )
        return _json_from_text(text)
    except Exception:
        return {}


def _render_results(results: list[dict]) -> str:
    return "\n".join(
        f"- {r.get('title','')} :: {r.get('snippet','')} ({r.get('url','')})"
        for r in results
    )


def generate_report(base_report: str, prompt: str) -> str:
    """Generate the analyst narrative on top of the deterministic data report.

    ``base_report`` already contains the correct numbers and tables. The model is
    explicitly forbidden from changing them; it only (re)writes the analytical
    and summary prose.
    """

    sys = (
        "你是资深投行股票研究分析师，擅长云计算 / 数据基础设施赛道的可比公司估值（Comps）。"
        "下面会给你一份已经计算好的分析底稿，其中所有数字、倍数、百分比、表格、图表引用、"
        "数据来源与免责声明都是正确且不可修改的。你的任务是：\n"
        "1) 重写「结论摘要」，给出 3-5 条有锋芒的结论和一句「一句话判断」；\n"
        "2) 重写各节的分析性文字（可比范围解读、Rule of 40 拆解读数、增长-估值解读、"
        "并购定价规律反推、反向声音/空头逻辑、最终定位与综合判断），要能体现数字之间的因果；\n"
        "3) 严格保持底稿中的表格、数字、倍数、百分比、情景表、图 1/2/3、数据来源与免责声明"
        "逐字不动；\n"
        "4) 不要编造任何底稿里没有的公司、数字或事件；\n"
        "5) 语言用简体中文、专业投行口吻，保持 Markdown 结构；\n"
        "6) 直接输出完整的最终报告，不要输出任何开场白或解释。"
    )
    user = f"原始需求：{prompt}\n\n分析底稿（数字与表格以此为准）：\n{base_report}"
    try:
        return _chat(
            [
                {"role": "system", "content": sys},
                {"role": "user", "content": user},
            ],
            temperature=0.3,
            max_tokens=16000,
        )
    except (
        urllib.error.URLError,
        urllib.error.HTTPError,
        KeyError,
        IndexError,
        TypeError,
        ValueError,
    ) as exc:
        print(f"[llm] 模型调用失败，已退回确定性模板：{exc}")
        return base_report
