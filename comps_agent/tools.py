"""工具（skill）注册表 —— 平台把「能力」变成可被调用、可被审计的标准化单元。

设计目标（对应 AI 平台 Demo 的路线图）：

1. **标准化**：每个能力声明 ``name / title / description / parameters``，其中
   ``description`` 和 ``parameters`` 就是给大模型看的说明（OpenAI function calling
   的 schema），所以现有能力可以零改造接到模型自主调用层。
2. **可审计**：所有调用都经过 :func:`call`，统一记录到 ``output/tool_calls.jsonl``
   （谁、何时、调了什么、参数、结果摘要、耗时、成功与否）。
3. **数据分级**：每个工具声明 ``scopes``（``public`` / ``internal``），模型路由时
   据此决定「这个工具的结果能不能进外部模型」——这是公司「数据不外传」要求的执行点。
4. **只读优先**：默认 ``read_only=True``；写操作必须显式声明，便于人工复核前先禁掉。

查看当前注册表：

    python -m comps_agent.tools           # 表格
    python -m comps_agent.tools --schema  # OpenAI function calling schema
"""

from __future__ import annotations

import contextvars
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

ROOT = Path(__file__).resolve().parent.parent
AUDIT_LOG = ROOT / "output" / "tool_calls.jsonl"

# 调用者（浏览器会话等）。GUI/Web 层在跑任务前 set_caller(job.sid)，
# 审计日志据此回答「谁在什么时候查了什么」；没有上下文时留空，不编造。
_CALLER: "contextvars.ContextVar[str]" = contextvars.ContextVar("tool_caller", default="")


def set_caller(value: str = "") -> None:
    """设置当前上下文的调用者标识（线程/协程内生效）。"""

    _CALLER.set(str(value or ""))


def current_caller() -> str:
    return _CALLER.get()


@dataclass(frozen=True)
class Tool:
    """One callable capability (a "skill") exposed to the platform."""

    name: str
    title: str
    description: str
    parameters: dict
    handler: Callable[..., Any]
    scopes: tuple[str, ...] = ("public",)
    read_only: bool = True
    source: str = ""
    tags: tuple[str, ...] = field(default_factory=tuple)
    # 额外的审计字段（不进工具返回值）：如知识库检索命中了哪些文件、用了哪种检索模式。
    audit_extra: Optional[Callable[[dict, Any], dict]] = None

    def schema(self) -> dict:
        """OpenAI-compatible function schema (ready for function calling)."""

        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


REGISTRY: dict[str, Tool] = {}


def register(tool: Tool) -> Tool:
    REGISTRY[tool.name] = tool
    return tool


def get(name: str) -> Optional[Tool]:
    return REGISTRY.get(name)


def all_tools() -> list[Tool]:
    return list(REGISTRY.values())


def describe() -> list[dict]:
    """All tools as OpenAI function-calling schemas."""

    return [t.schema() for t in all_tools()]


def value(tool: str, default=None, audit: bool = True, **kwargs):
    """Call a tool and return just its result (``default`` on failure).

    This is the convenience seam the existing pipeline uses, so every step goes
    through the registry (and therefore the audit log) without extra ceremony.
    """

    outcome = call(tool, audit=audit, **kwargs)
    return outcome.get("result", default) if outcome.get("ok") else default


def call(tool_name: str, audit: bool = True, **kwargs) -> dict:
    """Invoke a tool, returning ``{"ok": bool, ...}`` and writing an audit line.

    Errors never propagate: the caller (a pipeline step or the model loop) gets a
    structured failure it can reason about, and every attempt is auditable.
    """

    tool = REGISTRY.get(tool_name)
    started = time.time()
    if tool is None:
        result = {"ok": False, "error": f"未注册的工具：{tool_name}"}
    else:
        try:
            produced = tool.handler(**kwargs)
            result = {"ok": True, "result": produced}
        except Exception as exc:  # noqa: BLE001 - 工具失败不应打断整条流程
            result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    if audit:
        extra: dict = {}
        if tool is not None and tool.audit_extra is not None:
            try:
                extra = tool.audit_extra(kwargs, result) or {}
            except Exception as exc:  # noqa: BLE001 - 审计字段不能影响业务
                extra = {"audit_error": f"{type(exc).__name__}: {exc}"}
        _write_audit(tool_name, kwargs, result, time.time() - started, extra)
    return result


def _write_audit(name: str, args: dict, result: dict, seconds: float,
                 extra: Optional[dict] = None) -> None:
    record = {
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "tool": name,
        "args": {k: (str(v)[:200]) for k, v in (args or {}).items()},
        "ok": result.get("ok", False),
        "seconds": round(seconds, 3),
    }
    caller = current_caller()
    if caller:
        record["caller"] = caller
    if not result.get("ok"):
        record["error"] = str(result.get("error"))[:300]
    if extra:
        record.update(extra)
    try:
        AUDIT_LOG.parent.mkdir(parents=True, exist_ok=True)
        with AUDIT_LOG.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass  # 审计失败不影响业务


# --------------------------------------------------------------------------- #
# 注册现有能力（包装成标准工具）
# --------------------------------------------------------------------------- #


def _register_builtin_tools() -> None:
    from . import documents, ifind, kb, web, westock

    register(Tool(
        name="web_search",
        title="公开信息搜索",
        description=(
            "搜索公开网页，返回标题/摘要/链接。适用于查公司背景、融资、并购、行业新闻。"
            "注意：二手信息，必须交叉核对。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "搜索关键词"},
                "max_results": {"type": "integer", "description": "返回条数，默认 6", "default": 6},
            },
            "required": ["query"],
        },
        handler=lambda query, max_results=6: web.search(query, max_results=max_results),
        source="comps_agent/web.py",
        tags=("数据源", "公开数据"),
    ))

    register(Tool(
        name="us_fundamentals",
        title="美股基本面（SEC 10-Q）",
        description=(
            "按美股代码取 SEC XBRL 权威基本面：LTM 营收、GAAP 毛利率、单季同比增速、"
            "股本、现金、净债务。仅覆盖在美国 SEC 注册并按 10-Q 申报的公司。"
        ),
        parameters={
            "type": "object",
            "properties": {"ticker": {"type": "string", "description": "美股代码，如 SNOW"}},
            "required": ["ticker"],
        },
        handler=lambda ticker: web.sec_fundamentals(ticker),
        source="comps_agent/web.py",
        tags=("数据源", "权威数据"),
    ))

    register(Tool(
        name="us_quote",
        title="美股最新价",
        description="取美股最新成交价（美元），用于计算市值与 EV。",
        parameters={
            "type": "object",
            "properties": {"ticker": {"type": "string", "description": "美股代码"}},
            "required": ["ticker"],
        },
        handler=lambda ticker: web.nasdaq_price(ticker),
        source="comps_agent/web.py",
        tags=("数据源", "行情"),
    ))

    register(Tool(
        name="cn_search",
        title="A股/港股代码检索（腾讯自选股）",
        description="用公司名查 A股/港股/美股代码（返回带市场前缀的代码，如 sz002230）。",
        parameters={
            "type": "object",
            "properties": {"name": {"type": "string", "description": "公司名称，如 科大讯飞"}},
            "required": ["name"],
        },
        handler=lambda name: westock.search_code(name),
        source="comps_agent/westock.py",
        tags=("数据源", "A股"),
    ))

    register(Tool(
        name="cn_fundamentals",
        title="A股财务与行情（腾讯自选股）",
        description=(
            "按带前缀的代码取 A股 财报 TTM（营收、毛利率、单季增速、营业利润率）、"
            "有息负债/现金、注册资本与最新价，并折算成美元口径。"
        ),
        parameters={
            "type": "object",
            "properties": {"code": {"type": "string", "description": "带市场前缀的代码，如 sz002230"}},
            "required": ["code"],
        },
        handler=lambda code: westock.fundamentals(code),
        source="comps_agent/westock.py",
        tags=("数据源", "A股"),
    ))

    register(Tool(
        name="fx_rate",
        title="实时汇率",
        description="取 1 美元兑指定货币的实时汇率（CNY/HKD），用于跨市场口径折算。",
        parameters={
            "type": "object",
            "properties": {
                "currency": {"type": "string", "enum": ["CNY", "HKD", "USD"], "description": "目标货币"},
            },
            "required": ["currency"],
        },
        handler=lambda currency: dict(zip(("rate", "as_of", "live"), westock.usd_rate(currency))),
        source="comps_agent/westock.py",
        tags=("数据源", "汇率"),
    ))

    register(Tool(
        name="us_ticker_lookup",
        title="公司名 → 美股代码（SEC 名册）",
        description=(
            "用公司名在美国 SEC 注册人名单里查美股代码；查不到返回 null。"
            "用于把自然语言里的公司名解析成可查询的代码，并校验该公司是否在 SEC 注册。"
        ),
        parameters={
            "type": "object",
            "properties": {"name": {"type": "string", "description": "公司名称，如 Snowflake"}},
            "required": ["name"],
        },
        handler=lambda name: web.ticker_for_name(name),
        source="comps_agent/web.py",
        tags=("数据源", "校验"),
    ))

    register(Tool(
        name="us_earnings_release",
        title="美股财报新闻稿（8-K EX-99.1）",
        description=(
            "取美股公司最近一次 8-K 财报新闻稿（EX-99.1）的正文文本，"
            "这是公司自己披露 Non-GAAP 指标的第一手来源。"
        ),
        parameters={
            "type": "object",
            "properties": {"ticker": {"type": "string", "description": "美股代码"}},
            "required": ["ticker"],
        },
        handler=lambda ticker: web.sec_latest_earnings_text(ticker),
        source="comps_agent/web.py",
        tags=("数据源", "权威数据"),
    ))

    register(Tool(
        name="read_document",
        title="读取上传材料",
        description=(
            "读取用户上传的 Word/Excel/PPT/PDF/图片/文本/代码等文件，返回纯文本与元信息。"
            "用于解读目标公司发来的公司介绍、业务说明、财务摘要。"
            "PDF 与图片（png/jpg/tif/bmp/webp）如果本地抽不出可用文字——扫描件没有文字层、"
            "子集字体抽出乱码、或只有水印——会自动转内网 OCR 服务再试一次，"
            "OCR 结果同样要过可读性体检；OCR 没配或连不上时按普通解析失败处理，"
            "返回可操作的原因（扫描件 / 编码问题 / 装 pypdf）。"
        ),
        parameters={
            "type": "object",
            "properties": {"path": {"type": "string", "description": "文件路径"}},
            "required": ["path"],
        },
        handler=_read_document_payload,
        scopes=("internal",),   # 上传材料可能含内部信息 → 不允许送外部模型
        source="comps_agent/documents.py",
        tags=("文档", "内部数据"),
    ))

    register(Tool(
        name="document_to_docx",
        title="文档转可编辑 Word（版式还原 + 可选脱敏）",
        description=(
            "把 PDF / 图片 / Word / 文本转成可编辑的 .docx，版式尽量贴回原稿："
            "数字版 PDF 按逐行坐标还原（页面尺寸、页边距、字号、居中标题、缩进、"
            "表格、图片都在），扫描件与图片走内网 OCR 的结构化结果按层级还原。"
            "可选在导出前脱敏：phone / idcard / bank / email / uscc / amount，"
            "外加自定义关键词；style=token 换成标记（[手机号]），partial 保留头尾。"
            "mode=flow 是段落 + 真表格（便于编辑），absolute 逐行按原坐标浮动（最像原稿）。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "源文件路径（PDF / 图片 / Word / 文本）"},
                "out_path": {"type": "string", "description": "输出 .docx 路径（可选，默认与源文件同名同目录）"},
                "mode": {"type": "string", "enum": ["flow", "absolute"],
                         "description": "还原方式，默认 flow"},
                "rules": {"type": "array", "items": {"type": "string"},
                          "description": "要启用的脱敏规则 id，如 [\"phone\", \"email\"]；留空 = 不脱敏"},
                "keywords": {"type": "array", "items": {"type": "string"},
                             "description": "自定义脱敏关键词（按原文精确匹配）"},
                "style": {"type": "string", "enum": ["token", "partial"],
                          "description": "遮蔽方式，默认 token"},
                "mark_masks": {"type": "boolean",
                               "description": "是否在 Word 里用黄色底纹标出被遮掉的位置"},
            },
            "required": ["path"],
        },
        handler=_document_to_docx,
        scopes=("internal",),     # 原稿可能含内部信息 → 结果不许外发
        read_only=False,          # 会写 .docx
        source="comps_agent/desens.py",
        tags=("文档", "产出物", "内部数据"),
    ))

    register(Tool(
        name="write_table",
        title="制表（CSV）",
        description=(
            "把结构化数据写成表格文件（CSV，Excel/表格软件可直接打开）。"
            "入参为表头与数据行；返回写入的文件路径。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "headers": {"type": "array", "items": {"type": "string"}, "description": "表头"},
                "rows": {
                    "type": "array",
                    "items": {"type": "array"},
                    "description": "数据行（每行长度应与表头一致）",
                },
                "out_path": {"type": "string", "description": "输出文件路径（.csv）"},
            },
            "required": ["headers", "rows", "out_path"],
        },
        handler=_write_table,
        read_only=False,   # 会写文件，属于写操作
        source="comps_agent/tools.py",
        tags=("制表", "产出物"),
    ))

    register(Tool(
        name="make_chart",
        title="生成图表（SVG）",
        description=(
            "按类别与数据系列生成图表：kind=bar 为横向柱状图（可多系列对比），"
            "kind=line 为折线图。返回 SVG 文件路径，可直接嵌网页或在 Word 中引用。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["bar", "line"], "description": "图表类型"},
                "categories": {"type": "array", "items": {"type": "string"}, "description": "类别（横/纵轴标签）"},
                "series": {
                    "type": "array",
                    "description": "数据系列：[{name: 系列名, values: [数值...]}]",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "values": {"type": "array", "items": {"type": "number"}},
                        },
                        "required": ["name", "values"],
                    },
                },
                "out_path": {"type": "string", "description": "输出 SVG 路径"},
                "title": {"type": "string", "description": "图表标题（可选）"},
                "ref_line": {"type": "number", "description": "参考线（可选，如 Rule of 40 的 40）"},
            },
            "required": ["kind", "categories", "series", "out_path"],
        },
        handler=_make_chart,
        read_only=False,
        source="comps_agent/charts.py",
        tags=("可视化", "产出物"),
    ))

    register(Tool(
        name="export_report",
        title="导出报告（Word / PDF）",
        description=(
            "把 Markdown 报告导出成 Word(.docx) 或 PDF(.pdf)，保留标题层级、表格与列表。"
            "正文里的图表（charts/*.svg）会自动渲染成 PNG 并**内嵌进文档**。"
            "docx 由标准库生成，任何环境可用；pdf 需要带 reportlab 的 Python 运行时。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "markdown": {"type": "string", "description": "报告 Markdown 全文"},
                "out_path": {"type": "string", "description": "输出文件路径（扩展名会被纠正）"},
                "format": {"type": "string", "enum": ["docx", "pdf"], "default": "docx"},
                "title": {"type": "string", "description": "文档标题（可选）"},
            },
            "required": ["markdown", "out_path"],
        },
        handler=_export_report,
        read_only=False,
        source="comps_agent/export.py",
        tags=("产出物", "报告"),
    ))

    register(Tool(
        name="cn_notices",
        title="公司公告检索（A股/港股/美股）",
        description=(
            "按代码取公司最新公告列表（标题、时间、类型、公告 ID），"
            "可用类型筛选：0 全部 / 1 财务 / 2 配股 / 3 增发 / 4 股权变动 / 5 重大 / 6 风险 / 7 其他。"
            "需要正文时再用 cn_notice_detail 取。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "code": {"type": "string", "description": "带市场前缀的代码，如 sz002230"},
                "limit": {"type": "integer", "description": "条数，默认 10"},
                "notice_type": {"type": "integer", "description": "公告类型（0-7），默认全部"},
            },
            "required": ["code"],
        },
        handler=lambda code, limit=10, notice_type=None: westock.notices(
            code, limit=limit, notice_type=notice_type),
        source="comps_agent/westock.py",
        tags=("数据源", "公告"),
    ))

    register(Tool(
        name="cn_notice_detail",
        title="公告正文",
        description="按公告 ID 取正文（沪深为纯文本，港美返回 PDF 链接）。",
        parameters={
            "type": "object",
            "properties": {
                "notice_id": {"type": "string", "description": "公告 ID，如 nos1225589875"},
                "max_chars": {"type": "integer", "description": "截断长度，默认 8000"},
            },
            "required": ["notice_id"],
        },
        handler=lambda notice_id, max_chars=8000: westock.notice_detail(notice_id, max_chars=max_chars),
        source="comps_agent/westock.py",
        tags=("数据源", "公告"),
    ))

    register(Tool(
        name="cn_research",
        title="研报检索（个股/行业）",
        description=(
            "按代码取最新研报列表（标题、机构、评级、类型、研报 ID）。"
            "个股传 sz002230 这样的代码，行业可传板块代码。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "code": {"type": "string", "description": "带前缀的代码（个股或行业）"},
                "limit": {"type": "integer", "description": "条数，默认 8"},
            },
            "required": ["code"],
        },
        handler=lambda code, limit=8: westock.research(code, limit=limit),
        source="comps_agent/westock.py",
        tags=("数据源", "研报"),
    ))

    register(Tool(
        name="industry_oper",
        title="行业经营数据（价格/产量/销量）",
        description=(
            "按行业取经营指标时序（价格、产量、销量、收入等，共 28 个行业）。"
            "行业参数用中文名（如 计算机、煤炭）或标识（comp、coal），不要传板块代码。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "industry": {"type": "string", "description": "行业中文名或标识，如 计算机 / comp"},
                "date": {"type": "string", "description": "查询日期 YYYY-MM-DD（可选，默认最新）"},
            },
            "required": ["industry"],
        },
        handler=lambda industry, date=None: westock.industry_oper(industry, date=date),
        source="comps_agent/westock.py",
        tags=("数据源", "行业"),
    ))

    register(Tool(
        name="industry_list",
        title="可查行业清单",
        description="列出支持经营数据的 28 个行业（代码 + 名称），用于确认 industry_oper 的合法取值。",
        parameters={"type": "object", "properties": {}},
        handler=lambda: westock.industry_list(),
        source="comps_agent/westock.py",
        tags=("数据源", "行业"),
    ))

    # --- 同花顺 iFinD（HTTP 接口；SDK 无 macOS 版，见 ifind.py 模块说明）---------

    register(Tool(
        name="ifind_fundamentals",
        title="A股财务与估值快照（同花顺，TTM/时点分开）",
        description=(
            "一次取齐 A 股公司做可比公司表要的三类口径，返回值也按口径分成三组："
            "ttm=利润表类滚动 12 个月（营业收入/毛利/归母净利润/EBITDA），"
            "latest=资产负债表类最新报告期时点值（总资产/负债/货币资金/短期借款/应付债券），"
            "market=交易日当天（市盈率/市净率/总股本/收盘价）。"
            "注意：收入和净利润是累计披露的（三季报只有 9 个月），这里已经算成 TTM；"
            "现金和债务是时点值，不能做 TTM 也不要和 TTM 分母混用。"
            "与腾讯自选股（cn_fundamentals）互为交叉校验。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "codes": {"type": "string",
                          "description": "同花顺代码，多只用半角逗号连接，如 300033.SZ,600030.SH"},
                "period": {"type": "string",
                           "description": "报告期 YYYYMMDD，默认最近一个已过披露截止日的报告期"},
                "trade_date": {"type": "string",
                               "description": "交易日 YYYY-MM-DD（用于估值/股本/股价），默认今天"},
            },
            "required": ["codes"],
        },
        handler=lambda codes, period="", trade_date="": ifind.snapshot(
            codes, period=period, trade_date=trade_date),
        source="comps_agent/ifind.py",
        tags=("数据源", "A股", "权威数据"),
    ))

    register(Tool(
        name="ifind_basic_data",
        title="同花顺基础数据（任意指标）",
        description=(
            "按同花顺指标名取基础数据，支持多代码多指标。指标名需是有效名称"
            "（无效名会返回 errorcode -4210）。参数按指标顺序用分号分隔："
            "财报类传报告期（20240930），行情类传交易日（2025-01-13），不需要参数的留空。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "codes": {"type": "string", "description": "同花顺代码，逗号分隔"},
                "indicators": {"type": "string",
                               "description": "指标名，分号分隔，如 ths_revenue_stock;ths_gross_profit_stock"},
                "params": {"type": "string",
                           "description": "与指标一一对应的参数，分号分隔；无参数留空"},
            },
            "required": ["codes", "indicators"],
        },
        handler=lambda codes, indicators, params="": ifind.rows(
            ifind.basic_data(codes, indicators, params)),
        source="comps_agent/ifind.py",
        tags=("数据源", "A股"),
    ))

    register(Tool(
        name="ifind_series",
        title="同花顺日期序列",
        description=(
            "把指标按时间轴展开（日/周/月/季/半年/年），用于自算 TTM、估值倍数时序。"
            "globalparam 形如 Days:Tradedays,Fill:Previous,Interval:D；"
            "也可以用 date_sequence:2024-01-02,2024-02-01 指定自定义日期序列。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "codes": {"type": "string", "description": "同花顺代码，逗号分隔"},
                "indicators": {"type": "string", "description": "指标名，分号分隔"},
                "params": {"type": "string", "description": "指标参数，分号分隔"},
                "globalparam": {"type": "string",
                                "description": "日期序列设置，如 Days:Tradedays,Fill:Previous"},
                "begin": {"type": "string", "description": "开始日期 YYYY-MM-DD"},
                "end": {"type": "string", "description": "截止日期 YYYY-MM-DD"},
            },
            "required": ["codes", "indicators"],
        },
        handler=lambda codes, indicators, params="", globalparam="",
        begin="", end="": ifind.rows(
            ifind.date_sequence(codes, indicators, params, globalparam, begin, end)),
        source="comps_agent/ifind.py",
        tags=("数据源", "A股", "时序"),
    ))

    register(Tool(
        name="ifind_quotes",
        title="同花顺历史行情",
        description=(
            "取历史 K 线（日/周/月/年）。params 支持复权与币种，"
            "如 CPS:1（不复权）/CPS:2（前复权）/CPS:3（后复权）、Currency:RMB。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "codes": {"type": "string", "description": "同花顺代码，逗号分隔"},
                "indicators": {"type": "string",
                               "description": "指标，逗号分隔，如 open,high,low,close,volume"},
                "params": {"type": "string", "description": "如 CPS:2,Fill:Previous"},
                "begin": {"type": "string", "description": "开始日期 YYYY-MM-DD"},
                "end": {"type": "string", "description": "截止日期 YYYY-MM-DD"},
            },
            "required": ["codes", "indicators"],
        },
        handler=lambda codes, indicators, params="", begin="", end="": ifind.rows(
            ifind.history_quotes(codes, indicators, params, begin, end)),
        source="comps_agent/ifind.py",
        tags=("数据源", "行情"),
    ))

    register(Tool(
        name="ifind_realtime",
        title="同花顺实时行情 / 日内快照",
        description=(
            "mode=realtime 取最新一笔行情（多代码一次取）；"
            "mode=snapshot 取指定时间段的日内 tick/盘口。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "codes": {"type": "string", "description": "同花顺代码，逗号分隔"},
                "indicators": {"type": "string",
                               "description": "如 latest / open,high,low,latest"},
                "mode": {"type": "string", "enum": ["realtime", "snapshot"],
                         "description": "realtime=最新一笔；snapshot=日内快照，默认 realtime"},
                "begin": {"type": "string", "description": "snapshot 用，YYYY-MM-DD HH:MM:SS"},
                "end": {"type": "string", "description": "snapshot 用，YYYY-MM-DD HH:MM:SS"},
            },
            "required": ["codes", "indicators"],
        },
        handler=lambda codes, indicators, mode="realtime", begin="", end="":
        ifind.rows(ifind.snap_shot(codes, indicators, begin, end) if mode == "snapshot"
                   else ifind.real_time(codes, indicators)),
        source="comps_agent/ifind.py",
        tags=("数据源", "行情"),
    ))

    register(Tool(
        name="ifind_edb",
        title="同花顺经济数据库（宏观/行业）",
        description=(
            "取宏观、区域、全球、行业经济与利率数据。indicators 传 EDB 指标 ID"
            "（分号分隔，如 M001620253），ID 可在超级命令-经济数据库里查。"
            "指标多为月度/年度，窗口要够长才有数据点。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "indicators": {"type": "string", "description": "EDB 指标 ID，分号分隔"},
                "begin": {"type": "string", "description": "开始日期 YYYY-MM-DD"},
                "end": {"type": "string", "description": "截止日期 YYYY-MM-DD"},
            },
            "required": ["indicators"],
        },
        handler=lambda indicators, begin="", end="": ifind.rows(
            ifind.edb(indicators, "", begin, end)),
        source="comps_agent/ifind.py",
        tags=("数据源", "宏观"),
    ))

    register(Tool(
        name="ifind_wencai",
        title="同花顺问财（语义选股）",
        description=(
            "用自然语言条件选股，如「低市盈率」「近三个月涨幅前20的半导体股」。"
            "适合给可比公司组找外部候选、或校验模型凭记忆给出的候选名单。"
            "注意：按结果条数计费（实测一次 1073 只股票消耗 3219），不是免费接口。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "问财搜索语句"},
                "domain": {"type": "string", "description": "范围，默认 stock"},
                "limit": {"type": "integer", "description": "最多返回条数，默认 50"},
            },
            "required": ["query"],
        },
        handler=lambda query, domain="stock", limit=50: ifind.rows(
            ifind.wencai(query, domain))[:limit],
        source="comps_agent/ifind.py",
        tags=("数据源", "选股"),
    ))

    register(Tool(
        name="ifind_block",
        title="同花顺板块成分",
        description=(
            "取指数/板块的成分股（用于可比组候选池）。blockname 传板块 ID："
            "001005010=全部A股、001005260=上证50，更多 ID 在超级命令-板块ID查询里看。"
            "结果条数多、按条计费，非必要只取代码列。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "blockname": {"type": "string",
                              "description": "板块 ID，如 001005010（全部A股）/ 001005260（上证50）"},
                "date": {"type": "string", "description": "查询日期 YYYYMMDD 或 YYYY-MM-DD"},
                "reportname": {"type": "string", "description": "专题报表名，默认 p03291"},
                "outputpara": {"type": "string",
                               "description": "输出列，默认 p03291_f001,p03291_f002（日期+代码）"},
                "limit": {"type": "integer", "description": "最多返回条数，默认 100"},
            },
            "required": ["blockname"],
        },
        handler=lambda blockname, date="", reportname="p03291",
        outputpara="p03291_f001,p03291_f002", limit=100: _ifind_block(
            blockname, date, reportname, outputpara, limit),
        source="comps_agent/ifind.py",
        tags=("数据源", "板块"),
    ))

    register(Tool(
        name="ifind_notices",
        title="公司公告（同花顺）",
        description=(
            "按代码取公告列表（日期、简称、标题、PDF 链接、seq）。"
            "report_type 传同花顺公告类型编码（如 901 为一般公告），留空取全部。"
            "与 cn_notices（腾讯自选股）互为双源，可交叉核对。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "codes": {"type": "string", "description": "同花顺代码，逗号分隔"},
                "begin": {"type": "string", "description": "公告开始日期 YYYY-MM-DD"},
                "end": {"type": "string", "description": "公告结束日期 YYYY-MM-DD"},
                "report_type": {"type": "string", "description": "公告类型编码，如 901"},
                "limit": {"type": "integer", "description": "最多返回条数，默认 20"},
            },
            "required": ["codes"],
        },
        handler=lambda codes, begin="", end="", report_type="", limit=20: _ifind_notices(
            codes, begin, end, report_type, limit),
        source="comps_agent/ifind.py",
        tags=("数据源", "公告"),
    ))

    register(Tool(
        name="kb_index",
        title="知识库入库/更新",
        description=(
            "把文件或目录索引进本地知识库（支持 docx/xlsx/pptx/pdf/txt/md/csv/tsv/json/html）。"
            "按文件哈希增量更新：未变跳过、变了重编、删了清理；表格会自动转成键值行文本。"
            "同时为新增/变化的文本块生成本地向量（模型在本机离线运行，未变的块复用已有向量）；"
            "扫描件 PDF 本地抽不出可用文字时，会自动转内网 OCR 服务再试一次（配 "
            "COMPS_OCR_URL 才启用，只允许发往内网/组网地址）；服务不可用时退回普通解析失败。"
            "注意图片文件（png/jpg）不在收录范围内。"
            "知识库内容属于内部资料，除上述内网 OCR 外不产生任何外发请求。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "paths": {"type": "array", "items": {"type": "string"},
                          "description": "文件或目录路径列表"},
                "category": {"type": "string",
                             "description": "入库到哪个项目分类知识库；留空 = 未分类"},
                "owner": {"type": "string", "description": "提交人（可选）"},
                "vectors": {"type": "boolean",
                            "description": "是否同时更新向量索引，默认 true；false = 只更新关键词索引"},
                "rebuild_vectors": {"type": "boolean",
                                    "description": "先丢弃并重算全部向量（换模型/怀疑索引损坏时用），默认 false"},
            },
            "required": ["paths"],
        },
        # kb_dir 不在 JSON schema 里（模型看不到），只在代码/运维侧指定知识库根目录。
        handler=lambda paths, category="", owner="", vectors=True,
        rebuild_vectors=False, kb_dir=None: kb.index(
            paths,
            kb_dir=(kb.ensure_project(Path(kb_dir) if kb_dir else kb.DEFAULT_KB_DIR, category)
                    if category else (Path(kb_dir) if kb_dir else kb.DEFAULT_KB_DIR)),
            owner=owner, vectors=vectors, rebuild_vectors=rebuild_vectors),
        scopes=("internal",),
        read_only=False,
        source="comps_agent/kb.py",
        tags=("知识库", "内部数据"),
    ))

    register(Tool(
        name="kb_search",
        title="知识库检索（本地 BM25 + 向量混合）",
        description=(
            "在本地知识库里检索，返回命中片段及其来源文件、章节与相关度。"
            "关键词（BM25）+ 本地向量语义召回，用 RRF 融合：公司名、财务指标、证券代码、"
            "编号、年份、精确数字（如 278.2 / 0.42）靠关键词路径保证，"
            "「回款变慢 / 收款周期拉长」这类换一种说法的问题靠向量路径兜住。"
            "结果只包含本地资料（向量也在本机算），供生成带引用的回答。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "检索词或问题关键词"},
                "top_k": {"type": "integer", "description": "返回条数，默认 6"},
                "category": {"type": "string",
                             "description": "只搜某个项目分类知识库；留空 = 全局搜索所有分类"},
                "kind": {"type": "string", "enum": ["text", "table"], "description": "按块类型过滤（可选）"},
                "retrieval": {"type": "string", "enum": ["auto", "hybrid", "bm25", "vector"],
                              "description": "检索模式，默认 auto（混合；向量不可用时按配置降级 BM25）"},
            },
            "required": ["query"],
        },
        handler=lambda query, top_k=6, category="", kind=None,
        retrieval=None, kb_dir=None: kb.search_scope(
            query, kb_root=Path(kb_dir) if kb_dir else kb.DEFAULT_KB_DIR,
            scope=category or "", top_k=top_k, kind=kind, retrieval=retrieval),
        scopes=("internal",),
        source="comps_agent/kb.py",
        tags=("知识库", "内部数据"),
        audit_extra=lambda args, result: _kb_search_audit(result),
    ))

    register(Tool(
        name="kb_vector",
        title="知识库向量索引状态/重建",
        description=(
            "查看本地向量索引状态（模型是否就绪、覆盖率、是否需要重建），或安全重建向量索引。"
            "rebuild 只重算向量，不动原始文件与关键词索引；换模型、加载失败后补算都用它。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["status", "rebuild"],
                           "description": "status=只看状态；rebuild=重建向量索引"},
                "force": {"type": "boolean",
                          "description": "rebuild 时是否丢弃并重算全部向量，默认 false（只补缺失部分）"},
                "probe": {"type": "boolean",
                          "description": "status 时是否真正加载一次模型确认可推理，默认 false（更快）"},
            },
            "required": ["action"],
        },
        handler=lambda action, force=False, probe=False, kb_dir=None: _kb_vector(
            action, force, probe, kb_dir),
        scopes=("internal",),
        read_only=False,
        source="comps_agent/kb.py",
        tags=("知识库", "内部数据"),
        audit_extra=lambda args, result: _kb_vector_audit(result),
    ))


def _ifind_block(blockname: str, date: str = "", reportname: str = "p03291",
                 outputpara: str = "", limit: int = 100) -> list:
    """专题报表（板块成分）→ 逐行 dict；按 limit 截断，避免一次拉几千行。

    全部 A 股有 5000+ 行、按条计费（实测 5388 行 × 2 列消耗 10776），所以默认
    只取"日期 + 代码"两列并截断——需要成分别名时让调用方显式加列。
    """

    from . import ifind

    functionpara: dict = {"iv_type": "allcontract"}
    if date:
        functionpara["date"] = date.replace("-", "")
    if blockname:
        functionpara["blockname"] = blockname
    data = ifind.data_pool(reportname, functionpara, outputpara)
    return ifind.rows(data)[: max(1, int(limit))]


def _ifind_notices(codes: str, begin: str = "", end: str = "",
                   report_type: str = "", limit: int = 20) -> list:
    """公告查询 → 逐行 dict；日期缺省时回退到"近一年"，避免端点因缺参报错。"""

    import time as _time

    from . import ifind

    if not end:
        end = _time.strftime("%Y-%m-%d")
    if not begin:
        year, month, day = (int(x) for x in end.split("-")[:3])
        begin = f"{year - 1}-{month:02d}-{day:02d}"

    parts = [f"beginrDate:{begin}", f"endrDate:{end}"]
    if report_type:
        parts.append(f"reportType:{report_type}")
    output = "reportDate:Y,thscode:Y,secName:Y,ctime:Y,reportTitle:Y,pdfURL:Y,seq:Y"
    return ifind.rows(ifind.report_query(codes, ";".join(parts), output))[: max(1, int(limit))]


def _make_chart(kind: str, categories: list, series: list, out_path: str,
                title: str = "", ref_line=None):
    """图表工具的实现：把 [{name, values}] 转成 charts 期望的元组列表。"""

    from . import charts

    pairs = [
        (str(item.get("name", "")), [float(v) for v in (item.get("values") or [])])
        for item in (series or [])
    ]
    labels = [str(c) for c in (categories or [])]
    if (kind or "bar").lower() == "line":
        charts.generic_line(labels, pairs, Path(out_path), title=title)
    else:
        charts.generic_bar(labels, pairs, Path(out_path), title=title, ref_line=ref_line)
    return {"path": str(out_path), "kind": kind, "categories": len(labels),
            "series": len(pairs)}


def _export_report(markdown: str, out_path: str, format: str = "docx", title: str = ""):
    """导出工具的实现（Word / PDF）。"""

    from . import export

    return export.export(markdown, Path(out_path), fmt=format, title=title)


def _document_to_docx(path: str, out_path: str = "", mode: str = "flow",
                      rules: list | None = None, keywords: list | None = None,
                      style: str = "token", mark_masks: bool = False) -> dict:
    """文件脱敏页的实现：文件 → 可编辑 Word（版式还原 + 可选脱敏）。"""

    from . import desens

    src = Path(path).expanduser()
    try:
        data = src.read_bytes()
    except OSError as exc:
        return {"ok": False, "error": f"无法读取文件：{exc}"}
    target = Path(out_path).expanduser() if out_path else src.with_suffix(".docx")
    try:
        result = desens.convert(src.name, data, target.parent, mode=mode,
                                rule_ids=list(rules or []), keywords=list(keywords or []),
                                style=style, mark_masks=mark_masks)
    except desens.DesensError as exc:
        return {"ok": False, "error": str(exc)}
    written = Path(result["docx"]["path"])
    if written != target:                       # 文件名由源文件决定，如需指定则改名
        try:
            written.replace(target)
        except OSError:
            target = written
    return {"ok": True, "path": str(target), "engine": result["engine_label"],
            "mode": result["mode"], "stats": result["stats"],
            "redactions": result["redactions"], "notes": result["notes"]}


def _write_table(headers: list, rows: list, out_path: str) -> dict:
    """制表：写 CSV（标准库实现，零依赖；XLSX/Word/PDF 见路线图阶段一）。"""

    import csv

    path = Path(out_path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(list(headers))
        for row in rows:
            writer.writerow(list(row))
    return {"path": str(path), "rows": len(rows), "columns": len(headers)}


def _read_document_payload(path: str) -> dict:
    """读取一个文件 → 纯文本 + 元信息（工具的返回体）。

    ``ok=False`` 时**不返回正文**：那通常是解析失败（扫描件、特殊字体 PDF、不支持
    的格式），正文可能是乱码，交给模型只会得到"无法辨识"。
    """

    from . import documents

    doc = documents.read_document(path)
    return {**doc.meta(), "text": doc.text if doc.ok else ""}


def _kb_search_audit(result: dict) -> dict:
    """知识库检索的审计字段：查了什么、用了哪种检索模式、命中哪些文件。

    只记来源与相关度元数据，不写文档正文（审计日志不应成为内部文档的第二份副本）。
    """

    if not result.get("ok"):
        return {}
    data = result.get("result") or {}
    if not isinstance(data, dict):
        return {}
    hits = data.get("hits") or []
    vector = data.get("vector") or {}
    return {
        "retrieval": data.get("retrieval", ""),
        "bm25_mode": data.get("mode", ""),
        "hit_count": len(hits),
        "hit_files": [str(hit.get("path", "")) for hit in hits[:10]],
        "hit_sections": [str(hit.get("section", ""))[:80] for hit in hits[:10]],
        "vector_ready": bool(vector.get("ready")),
        "vector_coverage": vector.get("coverage"),
        "warnings": [str(w)[:160] for w in (data.get("warnings") or [])][:5],
    }


def _kb_vector(action: str, force: bool = False, probe: bool = False,
               kb_dir=None) -> dict:
    """向量索引状态 / 重建（不含任何文档内容）。"""

    from . import kb

    root = Path(kb_dir) if kb_dir else kb.DEFAULT_KB_DIR
    action = (action or "status").strip().lower()
    if action == "rebuild":
        outcome = kb.reindex_all(root, force=bool(force))
        stats = outcome.get("stats") or {}
        return {
            "action": "rebuild", "force": bool(force), "ok": bool(stats.get("ok")),
            "embedded": stats.get("embedded", 0), "reused": stats.get("reused", 0),
            "error": stats.get("error", ""), **outcome.get("status", {}),
        }
    if probe:
        projects = kb.list_projects(root)
        target = Path(projects[0]["dir"]) if projects else root
        return {"action": "status", **kb.vector_status(target, probe=True)}
    return {"action": "status", **kb.overview(root)["vector"]}


def _kb_vector_audit(result: dict) -> dict:
    """向量索引运维动作的审计字段（状态量，不含文档内容）。"""

    if not result.get("ok"):
        return {}
    data = result.get("result") or {}
    if not isinstance(data, dict):
        return {}
    return {
        "action": data.get("action", ""),
        "vector_ready": bool(data.get("ready")),
        "vector_coverage": data.get("coverage"),
        "vector_pending": data.get("pending"),
        "vector_corrupt": data.get("corrupt_vectors"),
        "vector_model": data.get("model", ""),
        "vector_error": str(data.get("error", ""))[:200],
    }


_register_builtin_tools()


def _main(argv: Optional[list[str]] = None) -> int:
    import sys

    args = argv if argv is not None else sys.argv[1:]
    if "--schema" in args:
        print(json.dumps(describe(), ensure_ascii=False, indent=2))
        return 0

    print(f"已注册工具 {len(REGISTRY)} 个：\n")
    print(f"{'名称':<18}{'用途':<26}{'数据等级':<12}{'只读':<6}来源")
    print("-" * 92)
    for tool in all_tools():
        scopes = "/".join(tool.scopes)
        print(f"{tool.name:<18}{tool.title:<26}{scopes:<12}{'是' if tool.read_only else '否':<6}{tool.source}")
    print("\n审计日志：output/tool_calls.jsonl")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
