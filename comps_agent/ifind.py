"""同花顺 iFinD 数据接口（HTTP 版）。

为什么走 HTTP 而不是官方 SDK
----------------------------
官方「数据接口」有两条路（见《01_数据接口部署说明》）：SDK 与 HTTP。
SDK 依赖本地二进制——官方 pip 包 ``iFinDAPI`` 只随包发布
``Linux/bin64/*.so`` 与 ``Windows/bin/x64/*.dll``，**没有 macOS 二进制**，
而 ``iFinDPy.py`` 全程用 ctypes 加载它们，在本机必然失败。所以本地开发环境
只能走 HTTP：只需要一个 ``refresh_token``，函数与端点见《02_数据接口产品手册》。

鉴权（见《01》第 22-23 页）
---------------------------
- ``refresh_token``：长期有效，到期日 = 账号到期日。账号续期、权限变更（试用转
  正式等）后**必须重取**；重取后所有环境旧的 refresh_token/access_token 全部失效。
  官方只给两个获取入口：Windows SDK 超级命令客户端，或网页版超级命令 → 账号详情。
  所以代码里不做账号密码登录，只提示人工去取。
- ``access_token``：用 refresh_token 换取，有效期 7 天；单个 token 最多绑 20 个 IP
  （报 ``Device exceed limit`` 时刷新 token 可重置绑定）。本模块自动缓存与续期。

配额（见《03_数据接口应用示例》第 19 页）
------------------------------------------
接口按三类分别计量：行情数据（``THS_HQ``/``THS_HF``/``THS_RQ``）、基础数据
（``THS_BD``/``THS_DS``/数据池）、EDB 数据（``THS_EDB``）。每次响应都带
``dataVol``（本次消耗量），:func:`usage` 累计本进程消耗，便于加调用上限。
``THS_DataStatistics``（查账号剩余额度）手册里只有 SDK 版本、没给 HTTP 端点，
所以额度查询需要人工在超级命令里看。

配置（.env，由 ``llm._load_dotenv`` 统一加载）
----------------------------------------------
    IFIND_REFRESH_TOKEN   必填，长期有效
    IFIND_ACCESS_TOKEN    可选，缓存用；留空则自动换取并写入 output/.ifind_token.json
    IFIND_BASE_URL        可选，默认 https://quantapi.51ifind.com
    IFIND_CACHE_TTL       可选，幂等接口（基础数据/EDB）的本地缓存秒数，默认 3600；
                          设 0 关闭缓存
"""

from __future__ import annotations

import hashlib
import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Iterable, Optional

ROOT = Path(__file__).resolve().parent.parent
CACHE_DIR = ROOT / ".cache" / "ifind"
TOKEN_FILE = ROOT / "output" / ".ifind_token.json"

DEFAULT_BASE = "https://quantapi.51ifind.com"
TIMEOUT = 40
# access_token 有效期 7 天，这里提前 1 天续期，避免边界上取数失败。
TOKEN_TTL = 7 * 24 * 3600
TOKEN_SKEW = 24 * 3600

# 按账号配额分类，只用于提示与统计（见模块 docstring）。
QUOTA_CLASS = {
    "cmd_history_quotation": "行情",
    "high_frequency": "行情",
    "real_time_quotation": "行情",
    "snap_shot": "行情",
    "basic_data_service": "基础",
    "date_sequence": "基础",
    "data_pool": "基础",
    "edb_service": "EDB",
}

_ENV_LOADED = False
_TOKEN_CACHE: dict[str, Any] = {}
_USAGE: dict[str, dict[str, int]] = {}


class IfindError(RuntimeError):
    """接口返回非 0 errorcode（或网络/鉴权失败）时抛出。

    ``tools.call`` 会把异常转成结构化失败并写审计，所以这里只负责带上
    errorcode / errmsg / 端点，方便定位（错误码含义用超级命令的「错误信息查询」）。
    """

    def __init__(self, errorcode: int, errmsg: str, endpoint: str = "") -> None:
        self.errorcode = errorcode
        self.errmsg = errmsg
        self.endpoint = endpoint
        super().__init__(f"iFinD {endpoint} 失败 errorcode={errorcode}: {errmsg}")


# ---------------------------------------------------------------------------
# 配置 / 环境
# ---------------------------------------------------------------------------


def _ensure_env() -> None:
    global _ENV_LOADED
    if _ENV_LOADED:
        return
    _ENV_LOADED = True
    try:
        from .llm import _load_dotenv

        _load_dotenv()  # 与 gui.py 一致：.env 里的 IFIND_* 由此进入环境变量
    except Exception:  # noqa: BLE001 - 配置加载失败不应让 import 出错
        pass


def _cfg(name: str, default: str = "") -> str:
    _ensure_env()
    return (os.environ.get(name) or default).strip()


def base_url() -> str:
    return _cfg("IFIND_BASE_URL", DEFAULT_BASE).rstrip("/")


def refresh_token() -> str:
    return _cfg("IFIND_REFRESH_TOKEN")


def available() -> bool:
    """有 refresh_token 就认为可调用（真正是否可用由第一次请求暴露）。"""

    return bool(refresh_token())


# ---------------------------------------------------------------------------
# 代码格式：同花顺 '002230.SZ' <-> 项目现用的 'sz002230'
# ---------------------------------------------------------------------------

_SUFFIX_TO_PREFIX = {"SH": "sh", "SZ": "sz", "BJ": "bj", "HK": "hk"}
_PREFIX_TO_SUFFIX = {v: k for k, v in _SUFFIX_TO_PREFIX.items()}


def to_ths(code: str) -> str:
    """项目风格代码 -> 同花顺代码。

    ``sz002230`` -> ``002230.SZ``；已经是同花顺格式（含点号，如 ``AAPL.O``）
    或裸美股代码（``SNOW``）则原样返回——美股后缀（``.O`` / ``.N``）取决于
    上市地，猜错会取不到数，所以交给调用方明确给出。
    """

    code = (code or "").strip()
    if not code or "." in code:
        return code
    lowered = code.lower()
    for prefix, suffix in _PREFIX_TO_SUFFIX.items():
        if lowered.startswith(prefix) and len(code) > len(prefix):
            return f"{code[len(prefix):].upper()}.{suffix}"
    return code


def from_ths(code: str) -> str:
    """同花顺代码 -> 项目风格代码（``002230.SZ`` -> ``sz002230``）。"""

    code = (code or "").strip()
    if "." not in code:
        return code
    body, _, suffix = code.rpartition(".")
    prefix = _SUFFIX_TO_PREFIX.get(suffix.upper())
    return f"{prefix}{body}" if prefix else code


# ---------------------------------------------------------------------------
# token 管理
# ---------------------------------------------------------------------------


def _read_token_cache() -> dict:
    if _TOKEN_CACHE:
        return _TOKEN_CACHE
    if TOKEN_FILE.exists():
        try:
            _TOKEN_CACHE.update(json.loads(TOKEN_FILE.read_text(encoding="utf-8")))
        except (ValueError, OSError):
            pass
    return _TOKEN_CACHE


def _write_token_cache(token: str, expires_at: float) -> None:
    _TOKEN_CACHE.update({"access_token": token, "expires_at": expires_at})
    try:
        TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
        TOKEN_FILE.write_text(json.dumps(_TOKEN_CACHE), encoding="utf-8")
    except OSError:
        pass  # 缓存写不进去不影响本次调用


def _post_raw(endpoint: str, payload: dict, headers: dict, timeout: int = TIMEOUT) -> dict:
    """发一次 POST 并解析 JSON；HTTP 错误原样抛出，交给上层区分 401。"""

    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"{base_url()}/api/v1/{endpoint}",
        data=body,
        headers={"Content-Type": "application/json", **headers},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - 固定 https 端点
        raw = resp.read()
    try:
        return json.loads(raw.decode("utf-8"))
    except ValueError as exc:
        raise IfindError(-1, f"响应不是合法 JSON: {raw[:200]!r}", endpoint) from exc


def _fetch_access_token() -> str:
    refresh = refresh_token()
    if not refresh:
        raise IfindError(
            -1,
            "未配置 IFIND_REFRESH_TOKEN。refresh_token 只能在 Windows 版超级命令客户端"
            "（工具-refresh_token查询）或网页版超级命令-账号详情里获取，"
            "网址 https://quantapi.10jqka.com.cn/gwstatic/static/ds_web/super-command-web/index.html",
            "get_access_token",
        )
    data = _post_raw(
        "get_access_token",
        {},
        {"refresh_token": refresh},
    )
    token = ((data.get("data") or {}).get("access_token") or "").strip()
    if not token:
        raise IfindError(
            int(data.get("errorcode") or -1),
            str(data.get("errmsg") or "未返回 access_token（refresh_token 可能已失效或账号到期）"),
            "get_access_token",
        )
    _write_token_cache(token, time.time() + TOKEN_TTL)
    return token


def access_token(force: bool = False) -> str:
    """取可用的 access_token：优先用缓存，过期或 force 时用 refresh_token 续取。"""

    if not force:
        cached = _read_token_cache()
        token = str(cached.get("access_token") or "").strip()
        if token and float(cached.get("expires_at") or 0) - TOKEN_SKEW > time.time():
            return token
    return _fetch_access_token()


def invalidate_token() -> None:
    """丢掉本地 access_token 缓存（下次调用重新用 refresh_token 换取）。"""

    _TOKEN_CACHE.pop("access_token", None)
    _TOKEN_CACHE.pop("expires_at", None)
    if TOKEN_FILE.exists():
        try:
            TOKEN_FILE.unlink()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# 统一请求
# ---------------------------------------------------------------------------


def _cache_path(endpoint: str, payload: dict) -> Path:
    key = hashlib.sha256(
        json.dumps([endpoint, payload], ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()[:32]
    return CACHE_DIR / f"{endpoint}-{key}.json"


def _cache_ttl() -> int:
    raw = _cfg("IFIND_CACHE_TTL", "3600")
    try:
        return max(0, int(raw))
    except ValueError:
        return 3600


def _record_usage(endpoint: str, data: dict) -> None:
    bucket = _USAGE.setdefault(endpoint, {"calls": 0, "datavol": 0})
    bucket["calls"] += 1
    try:
        bucket["datavol"] += int(data.get("dataVol") or 0)
    except (TypeError, ValueError):
        pass


def usage() -> dict:
    """本进程累计调用次数与 dataVol（按端点），用于自查配额消耗。"""

    total = {"calls": 0, "datavol": 0}
    by_class: dict[str, int] = {}
    for endpoint, bucket in _USAGE.items():
        total["calls"] += bucket["calls"]
        total["datavol"] += bucket["datavol"]
        name = QUOTA_CLASS.get(endpoint)
        if name:
            by_class[name] = by_class.get(name, 0) + bucket["datavol"]
    return {"endpoints": {k: dict(v) for k, v in _USAGE.items()},
            "总调用": total["calls"], "总数据量": total["datavol"], "分类数据量": by_class}


def request(
    endpoint: str,
    payload: dict,
    *,
    cache_ttl: Optional[int] = None,
    timeout: int = TIMEOUT,
    retries: int = 2,
) -> dict:
    """调用一个 HTTP 端点，返回解析后的响应体（``tables`` / ``dataVol`` / …）。

    - ``errorcode != 0`` 抛 :class:`IfindError`（调用方拿结构化失败，不静默返回空）。
    - 401 视为 access_token 失效：清缓存重取一次再试。
    - 网络抖动重试 ``retries`` 次（指数退避）。
    - ``cache_ttl`` 给定时落盘缓存（幂等端点用；行情类默认不缓存）。
    """

    ttl = _cache_ttl() if cache_ttl is None else cache_ttl
    path = _cache_path(endpoint, payload)
    if ttl and path.exists() and time.time() - path.stat().st_mtime < ttl:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            pass

    last_exc: Optional[Exception] = None
    for attempt in range(max(1, retries)):
        headers = {"access_token": access_token(), "ifindlang": "cn"}
        try:
            data = _post_raw(endpoint, payload, headers, timeout=timeout)
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                invalidate_token()
                try:
                    headers = {"access_token": access_token(force=True), "ifindlang": "cn"}
                    data = _post_raw(endpoint, payload, headers, timeout=timeout)
                except (urllib.error.HTTPError, urllib.error.URLError) as retry_exc:
                    last_exc = retry_exc
                    continue
            elif exc.code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                last_exc = exc
                time.sleep(1.5 * (attempt + 1))
                continue
            else:
                raise IfindError(-exc.code, f"HTTP {exc.code} {exc.reason}", endpoint) from exc
        except urllib.error.URLError as exc:
            last_exc = exc
            if attempt < retries - 1:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise IfindError(-1, f"网络不可用：{exc.reason}（若在公司网络，需放行 "
                                 "quantapi.51ifind.com:443 或配置代理，见《01》第 26-29 页）",
                             endpoint) from exc

        code = int(data.get("errorcode") or 0)
        if code != 0:
            raise IfindError(code, str(data.get("errmsg") or ""), endpoint)
        _record_usage(endpoint, data)
        if ttl:
            try:
                CACHE_DIR.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            except OSError:
                pass
        return data

    raise IfindError(-1, f"重试后仍失败：{last_exc}", endpoint)


def _codes(codes: str | Iterable[str]) -> str:
    if isinstance(codes, str):
        return codes
    return ",".join(to_ths(c) for c in codes)


# ---------------------------------------------------------------------------
# 数据函数（手册第 2-44 页逐个对应；函数名即手册里的 THS_XXX）
# ---------------------------------------------------------------------------


def basic_data(codes: str | Iterable[str], indicators: str | Iterable[str],
               params: str = "") -> dict:
    """``THS_BD``：基本资料 / 财务报表 / 盈利预测（多代码多指标，1 条 = 1 单元格）。"""

    indi = indicators if isinstance(indicators, str) else ";".join(indicators)
    parts = indi.split(";")
    given = params.split(";") if params else []
    indipara = [
        {"indicator": name, **({"indiparams": given[i].split(",")} if
                               i < len(given) and given[i] else {})}
        for i, name in enumerate(parts) if name
    ]
    return request("basic_data_service", {"codes": _codes(codes), "indipara": indipara})


def date_sequence(codes: str | Iterable[str], indicators: str | Iterable[str],
                  params: str = "", globalparam: str = "",
                  begin: str = "", end: str = "") -> dict:
    """``THS_DS``：日期序列（同一指标按时间轴展开，支持自定义日期序列）。"""

    indi = indicators if isinstance(indicators, str) else ";".join(indicators)
    given = params.split(";") if params else []
    indipara = []
    for i, name in enumerate(indi.split(";")):
        if not name:
            continue
        item: dict = {"indicator": name}
        if i < len(given) and given[i]:
            item["indiparams"] = given[i].split(",")
        indipara.append(item)
    payload: dict = {"codes": _codes(codes), "indipara": indipara}
    if globalparam:
        payload["functionpara"] = dict(
            kv.split(":", 1) for kv in globalparam.split(",") if ":" in kv
        )
    if begin:
        payload["startdate"] = begin.replace("-", "")
    if end:
        payload["enddate"] = end.replace("-", "")
    return request("date_sequence", payload)


def history_quotes(codes: str | Iterable[str], indicators: str | Iterable[str],
                   params: str = "", begin: str = "", end: str = "") -> dict:
    """``THS_HQ``：历史行情（日/周/月/年 + 复权 CPS + 币种 Currency）。"""

    indi = indicators if isinstance(indicators, str) else ",".join(indicators)
    payload: dict = {"codes": _codes(codes), "indicators": indi}
    if begin:
        payload["startdate"] = begin
    if end:
        payload["enddate"] = end
    if params:
        payload["functionpara"] = dict(
            kv.split(":", 1) for kv in params.split(",") if ":" in kv
        )
    return request("cmd_history_quotation", payload, cache_ttl=0)


def high_frequency(codes: str | Iterable[str], indicators: str | Iterable[str],
                   params: str = "", begin: str = "", end: str = "") -> dict:
    """``THS_HF``：分钟 K 线（1/3/5/10/15/30/60 分钟）。"""

    indi = indicators if isinstance(indicators, str) else ",".join(indicators)
    payload: dict = {"codes": _codes(codes), "indicators": indi}
    if begin:
        payload["starttime"] = begin
    if end:
        payload["endtime"] = end
    if params:
        payload["functionpara"] = dict(
            kv.split(":", 1) for kv in params.split(",") if ":" in kv
        )
    return request("high_frequency", payload, cache_ttl=0)


def real_time(codes: str | Iterable[str], indicators: str | Iterable[str]) -> dict:
    """``THS_RQ``：最新一笔行情（多代码多指标）。"""

    indi = indicators if isinstance(indicators, str) else ",".join(indicators)
    return request("real_time_quotation",
                   {"codes": _codes(codes), "indicators": indi}, cache_ttl=0)


def snap_shot(codes: str | Iterable[str], indicators: str | Iterable[str],
              begin: str = "", end: str = "") -> dict:
    """``THS_SS``：日内快照 / 盘口（tick）。"""

    indi = indicators if isinstance(indicators, str) else ",".join(indicators)
    payload: dict = {"codes": _codes(codes), "indicators": indi}
    if begin:
        payload["starttime"] = begin
    if end:
        payload["endtime"] = end
    return request("snap_shot", payload, cache_ttl=0)


def edb(indicators: str | Iterable[str], params: str = "",
        begin: str = "", end: str = "") -> dict:
    """``THS_EDB``：宏观经济数据库（指标 ID 用分号连接）。"""

    indi = indicators if isinstance(indicators, str) else ";".join(indicators)
    payload: dict = {"indicators": indi.replace(";", ",")}
    if begin:
        payload["startdate"] = begin
    if end:
        payload["enddate"] = end
    if params:
        payload["functionpara"] = dict(
            kv.split(":", 1) for kv in params.split(",") if ":" in kv
        )
    return request("edb_service", payload)


def report_query(codes: str | Iterable[str], params: str = "", output: str = "") -> dict:
    """``THS_ReportQuery``：公告查询（返回标题、时间、pdfURL 等）。

    ``params`` 形如 ``beginrDate:2024-01-01;endrDate:2024-12-31;reportType:901``；
    若不传日期，端点需要 ``beginrDate``/``endrDate`` 时由调用方补齐。
    """

    payload: dict = {"codes": _codes(codes)}
    functionpara: dict = {}
    for kv in params.split(";") if params else []:
        if ":" not in kv:
            continue
        key, value = kv.split(":", 1)
        if key in ("beginrDate", "endrDate"):
            payload[key] = value
        else:
            functionpara[key] = value
    if functionpara:
        payload["functionpara"] = functionpara
    if output:
        payload["outputpara"] = output
    return request("report_query", payload, cache_ttl=0)


def wencai(query: str, domain: str = "stock") -> dict:
    """``THS_WCQuery``（SDK 名 ``THS_WC``）：问财语义选股。

    注意：示例文档写着问财"不消耗流量"，但账号详情里它有独立配额而且**按"次"计**——
    实测这个正式版账号是 15,000 次、调 5 次记 5 次（和单次返回 1073 只股票无关）。
    所以别按"结果集免费"来用它：一次性筛选要控制调用次数。
    """

    return request("smart_stock_picking",
                   {"searchstring": query, "searchtype": domain}, cache_ttl=0)


def data_pool(reportname: str, functionpara: dict, outputpara: str = "") -> dict:
    """专题报表（数据池）：如 ``p03291`` 板块成分表。"""

    payload: dict = {"reportname": reportname, "functionpara": functionpara}
    if outputpara:
        payload["outputpara"] = outputpara
    return request("data_pool", payload)


def trade_dates(exchange: str = "SSE",
                params: str = "dateType:0,period:D,dateFormat:0",
                begin: str = "", end: str = "") -> dict:
    """``THS_DateQuery`` / ``THS_DateOffset``：交易日历、日期偏移。"""

    payload: dict = {"marketcode": exchange,
                     "functionpara": dict(
                         kv.split(":", 1) for kv in params.split(",") if ":" in kv
                     )}
    if begin:
        payload["startdate"] = begin
    if end:
        payload["enddate"] = end
    return request("get_trade_dates", payload)


# ---------------------------------------------------------------------------
# 结果拍平
# ---------------------------------------------------------------------------


# 条目层里不属于数据列的元信息（实测出现过的）。
_META_KEYS = ("thscode", "time", "marketCategory", "pricetype")


# ---------------------------------------------------------------------------
# 可比公司分析用到的指标预设（按口径分三类）
# ---------------------------------------------------------------------------
#
# 指标名全部实测过（手册没给全量列表，-4210 表示"指标名不存在或参数不合法"）。
#
# **口径是这一节的核心**：同一个接口里，利润表指标和资产负债表指标的"正确读法"
# 完全不同，混用会算错估值倍数（乘数分子是时点数、分母是期间数）：
#
#   flow   利润表 / 现金流量表 —— 披露出来的是**年初至今累计值**（三季报=9 个月，
#          不是 3 个月）。可比公司表里的收入、EBITDA、净利润要的是 **TTM**
#          （滚动 12 个月），直接拿"最近一期累计值"当分母会漏掉一个季度。
#          算法：``TTM = 本期累计 + 上年全年 - 上年同期累计``
#          （报告期是年末时该式自动退化成"本年全年"，所以不用特判。）
#   stock  资产负债表 —— 本来就是**时点值**，取**最新报告期**的数，做 TTM 没有意义。
#          现金、债务、总资产都属于这一类。
#   market 行情 / 估值 / 股本 —— 取**交易日当天**，与报告期无关。
#
# 参数形态也各不相同（实测）：
#   flow   传报告期，如 ``20240930``（也接受 ``2024-09-30``）
#   stock  传 ``报告期,1``（第二段 1=合并报表口径；只传报告期会返回 null）
#   market 传 ``交易日,100,交易日``（100=不复权；只传一个日期会返回 null）
FLOW_INDICATORS: dict[str, str] = {
    "ths_revenue_stock": "营业收入",
    "ths_gross_profit_stock": "毛利",
    "ths_np_atoopc_stock": "归母净利润",
    "ths_ebitda_stock": "EBITDA",
}

STOCK_INDICATORS: dict[str, str] = {
    "ths_total_assets_stock": "资产总计",
    "ths_total_liab_stock": "负债合计",
    "ths_currency_fund_stock": "货币资金",
    "ths_st_borrow_stock": "短期借款",
    "ths_bond_payable_stock": "应付债券",
    # 下面三个是从超级命令「指标函数查询」目录里抄来的权威 ID（实测见下）。
    # 带息债务/净债务是衍生指标，目录给的参数提示是 `8`（自动取最新报告期）；
    # 但 `报告期,1` 同样有效且可复现，所以统一用后者，避免"结果随今天变"。
    "ths_interest_bearing_debt_stock": "带息债务",
    "ths_net_debt_stock": "净债务",            # 实测 = 带息债务 − 货币资金
    "ths_holder_equity_mrq_stock": "股东权益(MRQ)",
}

MARKET_INDICATORS: dict[str, str] = {
    "ths_pe_stock": "市盈率",
    "ths_pb_stock": "市净率",
    "ths_total_shares_stock": "总股本(股)",
    "ths_close_price_stock": "收盘价",
}

# 同花顺**自己算好**的 TTM 指标（参数 `交易日,100`）。两个用途：
#   1) 直接可用——营业利润没有对应的原始科目 ID 落到我们手里，直接取它的 TTM；
#   2) **交叉校验**——营业收入的自算 TTM 与它实测**相对差异 0.0000%**
#      （2025-10-13：自算 51.1294 亿 vs 同花顺 51.1294 亿），
#      这验证了我们"本期累计 + 上年全年 − 上年同期累计"的算法与同花顺口径一致。
#      第二项填对应的原始指标名，用于自动比对；没有就填 None。
TTM_INDICATORS: dict[str, tuple[str, Optional[str]]] = {
    "ths_or_ttm_stock": ("营业收入(TTM)", "ths_revenue_stock"),
    "ths_operating_revenue_ttm_stock": ("营业总收入(TTM)", None),
    "ths_op_ttm_stock": ("营业利润(TTM)", None),
}

# 可比公司表的**营收**用「营业总收入」而不是「营业收入」——实测踩过坑：
# 东方财富(TTM) 营业收入 42.34 亿、营业总收入 197.17 亿，用前者算营业利润率会得到
# **403%**（营业利润比"营业收入"还大）；换成营业总收入是 86.57%，合理。
# 原因：券商/金融平台的利息净收入、投资收益计入营业总收入，但不计入营业收入。
# 其余四家（同花顺/中信证券/科大讯飞/中国平安）两种口径数值完全相同，所以换过来没有副作用。
REVENUE_INDICATOR = "ths_operating_revenue_ttm_stock"
REVENUE_FALLBACK = "ths_or_ttm_stock"

# 比率超出这个范围就认为"口径不对"而不是"公司特殊"，置空并标记待复核。
# 营业利润率 >150% 在正常报表里不可能出现。
MARGIN_BOUND = 1.5

# ⚠️ 同花顺自带的 ``ths_pe_stock`` / ``ths_pb_stock`` 与"市值 ÷ 我们自己算的 TTM 归母"
# **对不上**：实测同花顺 300033.SZ 在同一交易日给出 PE=82.4，而
# 市值 1502 亿 ÷ TTM 归母 36.56 亿 = 41.1，正好差 2 倍——说明它的 PE 用的是另一套
# 口径（大概率是扣非归母，或不同的年化方式），不是"总市值 / TTM 归母"。
# 所以报告里**不要**把这两个数和我们自算的倍数混在一张表里；要用就得整表统一口径。
# ``ths_total_shares_stock`` 是真正可用的：实测 5.376 亿股（2025-01-13）→
# 7.5264 亿股（2026-10-12），期间有过 10 送 4，所以算市值必须取**交易日当天**的股本。

NAME_INDICATOR = "ths_stock_short_name_stock"

# A 股定期报告的法定披露截止日：报告期 -> (月, 日, 跨年数)
_DISCLOSURE_DEADLINE = {
    "0331": (4, 30, 0),
    "0630": (8, 31, 0),
    "0930": (10, 31, 0),
    "1231": (4, 30, 1),   # 年报要在次年 4 月底前披露
}


def latest_report_period(today: str = "") -> str:
    """最近一个**已过法定披露截止日**的报告期（``YYYYMMDD``）。

    不能用"上一个已结束的季末"：10 月 13 日时 9 月末刚过、三季报还没披露，
    那样会取回一串 null。这里按披露截止日（一季报 4/30、中报 8/31、三季报 10/31、
    年报次年 4/30）判断，取最后一个已到期的报告期。
    """

    if not today:
        today = time.strftime("%Y-%m-%d")
    y, m, d = (int(x) for x in today.split("-")[:3])
    best = ""
    for year in (y - 1, y):
        for md, (dm, dd, offset) in _DISCLOSURE_DEADLINE.items():
            if (y, m, d) >= (year + offset, dm, dd):
                best = max(best, f"{year}{md}")
    return best


def prev_periods(period: str) -> tuple[str, str]:
    """TTM 需要的另外两段：``(上年全年, 上年同期)``。"""

    year, month_day = int(period[:4]), period[4:]
    return f"{year - 1}1231", f"{year - 1}{month_day}"


def _diff(later, earlier) -> Optional[float]:
    """两个累计值相减得到单季值；任一段缺失就返回 None。"""

    if later is None or earlier is None:
        return None
    try:
        return float(later) - float(earlier)
    except (TypeError, ValueError):
        return None


QUARTER_ENDS = ("0331", "0630", "0930", "1231")


def quarter_before(period: str) -> str:
    """上一个报告期：``0331`` -> 上年 ``1231``，其余往前推一季。

    用来把"年初至今累计"还原成**单季**（累计相减），可比公司表里的"最新单季同比"
    就靠它——直接用累计值算同比会得到"年初至今同比"，口径不一样。
    """

    year, month_day = int(period[:4]), period[4:]
    index = QUARTER_ENDS.index(month_day)
    return f"{year - 1}1231" if index == 0 else f"{year}{QUARTER_ENDS[index - 1]}"


def _params_for(names: list[str], kind: str, period: str, trade_date: str) -> str:
    """按口径生成与指标一一对应的参数串。"""

    if kind == "flow":
        value = period
    elif kind == "stock":
        value = f"{period},1"
    else:
        value = f"{trade_date},100,{trade_date}"
    return ";".join([value] * len(names))


def ttm(codes: str | Iterable[str], period: str = "",
        trade_date: str = "") -> list[dict]:
    """**流量项**的 TTM：``本期累计 + 上年全年 - 上年同期累计``。

    一共取 5 个报告期（本期、上一季、上年全年、上年同期、上年同期的上一季），
    每个报告期发一次请求（不是每个指标一次），固定 5 次调用：
    前三个算 TTM，五个一起把"累计"还原成**单季**、再算单季同比。
    任何一段缺失就把该指标留空——宁可不给，也不给一个少算一个季度的假数。

    另外花 1 次调用取同花顺自带的 TTM 指标，附在 ``ths_ttm`` 里做交叉校验：
    两者对不上（>0.5%）时 ``ttm_check.mismatch`` 为 True，说明口径或数据出了问题，
    下游据此把这一行标成"需复核"，而不是闷头用。
    """

    period = period or latest_report_period()
    trade_date = trade_date or time.strftime("%Y-%m-%d")
    names = list(FLOW_INDICATORS)
    prev_fy, prev_same = prev_periods(period)
    prev_q, prev_same_q = quarter_before(period), quarter_before(prev_same)
    same = ";".join(names)

    def fetch(p: str) -> dict[str, dict]:
        return {row.get("thscode", ""): row
                for row in rows(basic_data(codes, same, _params_for(names, "flow", p, "")))}

    current = fetch(period)
    shifted = {p: fetch(p) for p in (prev_q, prev_fy, prev_same, prev_same_q)}
    last_fy, last_same = shifted[prev_fy], shifted[prev_same]

    ready_names = list(TTM_INDICATORS)
    ready: dict[str, dict] = {}
    try:
        for row in rows(basic_data(
                codes, ";".join(ready_names),
                ";".join([f"{trade_date},100"] * len(ready_names)))):
            ready[row.get("thscode", "")] = row
    except IfindError:
        ready = {}          # 交叉校验拿不到不该让主流程失败

    out = []
    for code, row in current.items():
        item: dict = {"thscode": code, "period": period,
                      "prev_year_end": prev_fy, "prev_same_period": prev_same}
        for name in names:
            now = row.get(name)
            base = last_fy.get(code, {}).get(name)
            back = last_same.get(code, {}).get(name)
            if now is None or base is None or back is None:
                item[name] = None
            else:
                try:
                    item[name] = float(now) + float(base) - float(back)
                except (TypeError, ValueError):
                    item[name] = None

        # 单季同比：先把"累计"差成本季，再与去年同季比 —— 口径 = "最新单季 YoY"
        growth: dict[str, Optional[float]] = {}
        for name in names:
            this_year = _diff(row.get(name), shifted[prev_q].get(code, {}).get(name))
            last_year = _diff(shifted[prev_same].get(code, {}).get(name),
                              shifted[prev_same_q].get(code, {}).get(name))
            growth[name] = ((this_year / last_year - 1.0)
                            if (this_year and last_year) else None)
        item["growth"] = growth

        # 同花顺自带的 TTM 一并平铺进来（它们也是 TTM 口径，和自算值同层才方便比对）
        theirs = {name: ready.get(code, {}).get(name) for name in ready_names}
        item.update(theirs)
        checks = {}
        for name, (label, raw) in TTM_INDICATORS.items():
            ours, other = (item.get(raw) if raw else None), theirs.get(name)
            if not isinstance(ours, (int, float)) or not isinstance(other, (int, float)):
                continue
            ratio = abs(ours - other) / abs(ours) if ours else None
            checks[name] = {"指标": label, "自算": ours, "同花顺": other,
                            "相对差异": ratio, "mismatch": bool(ratio and ratio > 0.005)}
        item["ttm_check"] = checks
        out.append(item)
    return out


def latest_balance(codes: str | Iterable[str], period: str = "") -> list[dict]:
    """**存量项**：最新报告期的时点值（总资产/负债/货币资金/借款等）。"""

    period = period or latest_report_period()
    names = list(STOCK_INDICATORS)
    return rows(basic_data(codes, ";".join(names),
                           _params_for(names, "stock", period, "")))


def market_snapshot(codes: str | Iterable[str], trade_date: str = "") -> list[dict]:
    """**行情/估值/股本**：交易日当天的值。"""

    trade_date = trade_date or time.strftime("%Y-%m-%d")
    names = list(MARKET_INDICATORS)
    return rows(basic_data(codes, ";".join(names),
                           _params_for(names, "market", "", trade_date)))


def snapshot(codes: str | Iterable[str], period: str = "",
             trade_date: str = "") -> list[dict]:
    """可比公司分析要的 A 股快照，**三种口径分开给**。

    返回 ``[{thscode, name, ttm:{…}, latest:{…}, market:{…}, period, trade_date}]``：

    - ``ttm``    利润表类，滚动 12 个月（收入 / 毛利 / 归母净利润 / EBITDA）
    - ``latest`` 资产负债表类，最新报告期时点值（总资产 / 负债 / 货币资金 / 短期借款 / 应付债券）
    - ``market`` 交易日当天（市盈率 / 市净率 / 总股本 / 收盘价）

    刻意不做成一张平表：三类字段的时间口径不同，混在一层里下游很容易拿资产负债表的
    时点值去配利润表的 TTM，那样除了 EV/Sales 之外的分母全是错的。
    """

    period = period or latest_report_period()
    trade_date = trade_date or time.strftime("%Y-%m-%d")

    flows = {row["thscode"]: row for row in ttm(codes, period, trade_date)}
    stocks = {row.get("thscode", ""): row for row in latest_balance(codes, period)}
    markets = {row.get("thscode", ""): row for row in market_snapshot(codes, trade_date)}
    name_rows = rows(basic_data(codes, NAME_INDICATOR, ""))

    out = []
    for row in name_rows:
        code = row.get("thscode", "")
        flow = flows.get(code, {})
        ttm_group = {k: v for k, v in flow.items()
                     if k in FLOW_INDICATORS or k in TTM_INDICATORS}
        growth = flow.get("growth") or {}
        revenue = ttm_group.get("ths_revenue_stock")
        gross = ttm_group.get("ths_gross_profit_stock")
        operating = ttm_group.get("ths_op_ttm_stock")
        out.append({
            "thscode": code,
            "name": row.get(NAME_INDICATOR),
            "period": period,
            "trade_date": trade_date,
            "ttm": ttm_group,
            "ttm_check": flow.get("ttm_check", {}),
            "latest": {k: v for k, v in stocks.get(code, {}).items()
                       if k in STOCK_INDICATORS},
            "market": {k: v for k, v in markets.get(code, {}).items()
                       if k in MARKET_INDICATORS},
            "growth": growth,
            # 比率在这里统一算，避免下游各算各的（尤其别拿时点值配 TTM 分母）
            "derived": _derived(ttm_group, growth),
        })
    return out


def _derived(ttm_group: dict, growth: dict) -> dict:
    """由 TTM 组算出报告需要的比率；口径可疑的置空并在 ``suspect`` 里留名。

    营收分母优先用「营业总收入」（见 :data:`REVENUE_INDICATOR` 的说明），
    拿不到才退回「营业收入」。
    """

    revenue = ttm_group.get(REVENUE_INDICATOR) or ttm_group.get(REVENUE_FALLBACK)
    out = {
        "revenue_used": REVENUE_INDICATOR if ttm_group.get(REVENUE_INDICATOR)
        else REVENUE_FALLBACK,
        "gross_margin": _ratio(ttm_group.get("ths_gross_profit_stock"), revenue),
        "op_margin": _ratio(ttm_group.get("ths_op_ttm_stock"), revenue),
        "revenue_growth_yoy": growth.get("ths_revenue_stock"),
        "suspect": [],
    }
    for name in ("gross_margin", "op_margin"):
        value = out[name]
        if value is not None and abs(value) > MARGIN_BOUND:
            out[name] = None
            out["suspect"].append(name)
    return out


def _ratio(numerator, denominator) -> Optional[float]:
    """同口径相除；分母缺失或为 0 时返回 None（不返回 0，避免假装有数）。"""

    if not isinstance(numerator, (int, float)) or not denominator:
        return None
    try:
        return float(numerator) / float(denominator)
    except (TypeError, ValueError):
        return None


def to_metrics(row: dict, fx: float, fx_as_of: str = "", fx_live: bool = False) -> dict:
    """把一行 :func:`snapshot` 换算成流水线口径（美元十亿 / 小数）。

    返回结构与 :func:`westock.fundamentals` **保持一致**，所以 ``live_data`` 里
    那条 A 股分支可以无差别消费，不用为数据源分叉——只是来源标签和精度不同。
    ``fx`` 是"1 美元兑人民币"，与 westock 一样由实时汇率提供。
    """

    ttm = row.get("ttm") or {}
    latest = row.get("latest") or {}
    market = row.get("market") or {}
    derived = row.get("derived") or {}

    def to_usd(value) -> Optional[float]:
        """人民币元 -> 美元十亿。"""

        if not isinstance(value, (int, float)):
            return None
        return value / fx / 1e9

    # 营收用「营业总收入(TTM)」，拿不到才退回「营业收入(TTM)」
    revenue = ttm.get(REVENUE_INDICATOR) or ttm.get(REVENUE_FALLBACK)

    price = market.get("ths_close_price_stock")        # 本币，与 westock 口径一致
    shares = market.get("ths_total_shares_stock")      # 取交易日当天，不能用报告期的
    market_cap = (price * shares / fx / 1e9) if (price and shares and fx) else None

    # 净债务优先用同花顺现成的；它没给（实测中信证券这类券商返回 None）就用
    # `带息债务 − 货币资金` 兜底——这个等式在东方财富（4013.62−1537.32=2476.30
    # vs 同花顺给的 2476.29）和同花顺（0−124.49=−124.49）上都精确成立，并把
    # "这是算出来的"标出来，不冒充原始指标。
    net_debt = latest.get("ths_net_debt_stock")
    derived_net_debt = False
    if net_debt is None:
        debt = latest.get("ths_interest_bearing_debt_stock")
        cash = latest.get("ths_currency_fund_stock")
        if debt is not None and cash is not None:
            net_debt, derived_net_debt = debt - cash, True

    return {
        "code": row.get("thscode"),
        "name": row.get("name"),
        "currency": "CNY",
        "price": price,
        "market_cap_b": market_cap,
        "ltm_revenue": to_usd(revenue),
        "gross_margin": derived.get("gross_margin"),
        "growth": derived.get("revenue_growth_yoy"),
        "op_margin": derived.get("op_margin"),
        "shares_outstanding": (shares / 1e9) if shares else None,
        "net_debt": to_usd(net_debt),
        "net_debt_derived": derived_net_debt,
        # PE/PB 是金融业唯一适用的倍数口径，别丢掉（同花顺 market 组里本来就取了）
        "pe": market.get("ths_pe_stock"),
        "pb": market.get("ths_pb_stock"),
        "period": row.get("period"),
        "trade_date": row.get("trade_date"),
        "ttm_check": row.get("ttm_check") or {},
        "suspect": derived.get("suspect") or [],
        "fx": fx,
        "fx_as_of": fx_as_of,
        "fx_live": fx_live,
    }


def quality_label(data: dict) -> str:
    """报告里显示的来源标签：写清口径、报告期，以及是否有交叉校验告警。"""

    parts = [f"同花顺 iFinD（A股，TTM 口径，报告期 {data.get('period') or 'n/a'}"]
    if data.get("fx"):
        parts.append(f"，人民币按 1 美元≈{data['fx']:.4f} 元折算）")
    else:
        parts.append("）")
    text = "".join(parts)
    mismatched = [k for k, v in (data.get("ttm_check") or {}).items() if v.get("mismatch")]
    if mismatched:
        text += "｜注意：自算 TTM 与同花顺自带 TTM 不一致，需复核"
    if data.get("suspect"):
        text += f"｜注意：{'、'.join(data['suspect'])} 口径可疑已置空，需复核"
    return text


def _cell(value, index: int, width: int):
    """取第 index 行的值；单元素列表按标量广播（EDB 的 ``id`` 就是这种）。"""

    if not isinstance(value, list):
        return value
    if len(value) == width:
        return value[index]
    if len(value) == 1:
        return value[0]
    return value[index] if index < len(value) else None


def rows(data: dict) -> list[dict]:
    """把响应拍成逐行 dict，抹平实测到的四种形状。

    同一个函数在不同端点下返回的结构并**不一致**（官方手册没有写全，以下均为实测）：

    ===========================  ==============================================
    端点                          形状
    ===========================  ==============================================
    ``basic_data_service``       一条证券一个 ``table``，每个指标是长度 1 的列表
    ``date_sequence``            条目层有 ``time``，``table`` 里各指标与 time 等长
    ``cmd_history_quotation``    同上
    ``high_frequency``/``snap_shot``  同上
    ``report_query``             只有 ``table``，各列等长、**没有** time 键
    ``smart_stock_picking``      同 ``report_query``（列名还可能带 ``[20261013]``）
    ``data_pool``                同 ``report_query``（专题报表）
    ``edb_service``              一个指标一个条目，``id``/``time``/``value`` 并列在
                                 条目层（**没有** ``table``）；``id`` 长度为 1 要广播
    ``get_trade_dates``          ``tables`` 直接是 dict ``{"time": [...]}``
    ===========================  ==============================================
    """

    tables = data.get("tables")
    if isinstance(tables, dict):
        tables = [tables]

    out: list[dict] = []
    for entry in tables or []:
        if not isinstance(entry, dict):
            continue
        code = entry.get("thscode")
        body = entry.get("table")
        if isinstance(body, dict):
            columns = dict(body)
            times = entry.get("time") or columns.pop("time", None) or []
        else:  # EDB / 日期查询：列就在条目层
            columns = {k: v for k, v in entry.items() if k not in _META_KEYS}
            times = entry.get("time") or []

        width = len(times) or max(
            (len(v) for v in columns.values() if isinstance(v, list)), default=1)
        for i in range(max(1, width)):
            row: dict = {}
            if code:
                row["thscode"] = code
            if times:
                row["time"] = times[i] if i < len(times) else None
            for name, value in columns.items():
                row[name] = _cell(value, i, width)
            out.append(row)
    return out
