"""同花顺 iFinD HTTP 接入层测试（全部离线：urlopen 被打桩，不发真实请求）。

覆盖：代码格式互转、token 获取/缓存/401 续期、错误码转异常、幂等接口缓存、
dataVol 计量、``tables`` 拍平（基础数据窄表 + 日期序列）。
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from comps_agent import ifind


class _Resp:
    """urlopen 的最小替身（上下文管理器 + read）。"""

    def __init__(self, payload: dict) -> None:
        self._raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> "_Resp":
        return self

    def __exit__(self, *exc) -> bool:
        return False


TOKEN_RESPONSE = {"errorcode": 0, "data": {"access_token": "at-test"}}


def _patch_urlopen(handler, handle_token: bool = False):
    """把 urlopen 换成 handler(url, headers, payload) -> dict，并记录调用。

    默认把 ``get_access_token`` 端点也交给 handler；除非某个用例专门测 token 流程
    （``handle_token=True``），否则统一返回一个固定的 access_token，避免每个用例
    都要重复写 token 响应。
    """

    calls: list[tuple[str, dict, dict]] = []

    def _open(req, timeout=None):  # noqa: ANN001
        url = req.full_url
        headers = {k.lower(): v for k, v in dict(req.headers).items()}
        payload = json.loads(req.data.decode("utf-8")) if req.data else {}
        calls.append((url, headers, payload))
        if url.endswith("/api/v1/get_access_token") and not handle_token:
            return _Resp(TOKEN_RESPONSE)
        return _Resp(handler(url, headers, payload))

    return mock.patch.object(ifind.urllib.request, "urlopen", _open), calls


class IfindTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        patcher_env = mock.patch.object(ifind, "_ensure_env", lambda: None)
        patcher_env.start()
        self.addCleanup(patcher_env.stop)
        for name, value in (("IFIND_REFRESH_TOKEN", "rt-123"),
                            ("IFIND_ACCESS_TOKEN", ""),
                            ("IFIND_BASE_URL", "https://quantapi.51ifind.com"),
                            ("IFIND_CACHE_TTL", "3600")):
            patcher = mock.patch.dict(os.environ, {name: value})
            patcher.start()
            self.addCleanup(patcher.stop)
        for attr, value in (("TOKEN_FILE", root / "token.json"),
                            ("CACHE_DIR", root / "cache")):
            patcher = mock.patch.object(ifind, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        ifind._TOKEN_CACHE.clear()  # noqa: SLF001 - 测试间不串缓存
        ifind._USAGE.clear()  # noqa: SLF001


class TestCodeFormat(IfindTestCase):
    def test_prefix_and_suffix_round_trip(self) -> None:
        self.assertEqual(ifind.to_ths("sz002230"), "002230.SZ")
        self.assertEqual(ifind.to_ths("sh600030"), "600030.SH")
        self.assertEqual(ifind.to_ths("bj430047"), "430047.BJ")
        self.assertEqual(ifind.from_ths("002230.SZ"), "sz002230")
        self.assertEqual(ifind.from_ths("600030.SH"), "sh600030")

    def test_ambiguous_or_already_ths_codes_pass_through(self) -> None:
        # 美股后缀取决于上市地，不做猜测：原样传给接口，让接口报错而不是取错数。
        for code in ("SNOW", "AAPL.O", "00700.HK", ""):
            self.assertEqual(ifind.to_ths(code), code)

    def test_list_input_is_converted(self) -> None:
        patcher, calls = _patch_urlopen(
            lambda url, h, p: {"errorcode": 0, "tables": [], "dataVol": 0})
        with patcher:
            ifind.real_time(["sz002230", "600030.SH"], "latest")
        self.assertEqual(calls[-1][2]["codes"], "002230.SZ,600030.SH")


class TestToken(IfindTestCase):
    def test_missing_refresh_token_gives_actionable_error(self) -> None:
        with mock.patch.dict(os.environ, {"IFIND_REFRESH_TOKEN": ""}):
            with self.assertRaises(ifind.IfindError) as ctx:
                ifind.access_token()
        self.assertIn("IFIND_REFRESH_TOKEN", str(ctx.exception))
        self.assertIn("super-command-web", str(ctx.exception))

    def test_token_fetched_from_refresh_token_and_cached(self) -> None:
        def handler(url, headers, payload):
            self.assertTrue(url.endswith("/api/v1/get_access_token"))
            self.assertEqual(headers.get("refresh_token"), "rt-123")
            return {"errorcode": 0, "data": {"access_token": "at-1"}}

        patcher, calls = _patch_urlopen(handler, handle_token=True)
        with patcher:
            self.assertEqual(ifind.access_token(), "at-1")
            self.assertEqual(ifind.access_token(), "at-1")  # 走缓存，不再请求
        self.assertEqual(len(calls), 1)
        self.assertTrue(ifind.TOKEN_FILE.exists())

    def test_expired_cache_is_replaced(self) -> None:
        ifind._TOKEN_CACHE.update({"access_token": "old", "expires_at": 0})  # noqa: SLF001
        patcher, calls = _patch_urlopen(
            lambda url, h, p: {"errorcode": 0, "data": {"access_token": "new"}},
            handle_token=True)
        with patcher:
            self.assertEqual(ifind.access_token(), "new")
        self.assertEqual(len(calls), 1)

    def test_401_refreshes_token_and_retries_once(self) -> None:
        state = {"tokens": [], "data_calls": 0}

        def handler(url, headers, payload):
            if url.endswith("get_access_token"):
                state["tokens"].append(headers.get("refresh_token"))
                return {"errorcode": 0, "data": {"access_token": f"at-{len(state['tokens'])}"}}
            state["data_calls"] += 1
            if state["data_calls"] == 1:
                raise ifind.urllib.error.HTTPError(url, 401, "Unauthorized", {}, None)
            return {"errorcode": 0, "tables": [{"thscode": "002230.SZ", "table": {"latest": [1]}}],
                    "dataVol": 1}

        ifind._TOKEN_CACHE.update({"access_token": "stale",  # noqa: SLF001
                                   "expires_at": ifind.time.time() + 10 ** 6})
        patcher, _ = _patch_urlopen(handler, handle_token=True)
        with patcher:
            data = ifind.real_time("sz002230", "latest")
        self.assertEqual(data["errorcode"], 0)
        self.assertEqual(state["data_calls"], 2)  # 第一次 401，续期后重试成功
        self.assertEqual(len(state["tokens"]), 1)


class TestRequest(IfindTestCase):
    def _env(self, handler):
        return _patch_urlopen(handler)

    def test_nonzero_errorcode_raises_with_context(self) -> None:
        patcher, _ = self._env(
            lambda url, h, p: {"errorcode": -201, "errmsg": "重复登录"})
        with patcher:
            with self.assertRaises(ifind.IfindError) as ctx:
                ifind.trade_dates()
        self.assertEqual(ctx.exception.errorcode, -201)
        self.assertEqual(ctx.exception.endpoint, "get_trade_dates")
        self.assertIn("重复登录", str(ctx.exception))

    def test_idempotent_endpoint_hits_disk_cache(self) -> None:
        def handler(url, headers, payload):
            if url.endswith("get_access_token"):
                return {"errorcode": 0, "data": {"access_token": "at-1"}}
            return {"errorcode": 0, "tables": [], "dataVol": 3}

        patcher, calls = self._env(handler)
        with patcher:
            ifind.trade_dates("SSE", "dateType:0,period:D,dateFormat:0", "2024-01-01", "2024-01-31")
            ifind.trade_dates("SSE", "dateType:0,period:D,dateFormat:0", "2024-01-01", "2024-01-31")
        data_calls = [u for u, _, _ in calls if "get_trade_dates" in u]
        self.assertEqual(len(data_calls), 1)

    def test_quote_endpoints_are_never_cached(self) -> None:
        patcher, calls = self._env(
            lambda url, h, p: {"errorcode": 0, "tables": [], "dataVol": 1})
        with patcher:
            ifind.real_time("sz002230", "latest")
            ifind.real_time("sz002230", "latest")
        self.assertEqual(len([u for u, _, _ in calls if "real_time_quotation" in u]), 2)

    def test_usage_accumulates_datavol_by_class(self) -> None:
        patcher, _ = self._env(
            lambda url, h, p: {"errorcode": 0, "tables": [], "dataVol": 5})
        with patcher:
            ifind.basic_data("sz002230", "ths_close_price_stock", "20250113,100")
            ifind.edb("M001620253", "", "2024-01-01", "2024-02-01")
        summary = ifind.usage()
        self.assertEqual(summary["总调用"], 2)
        self.assertEqual(summary["总数据量"], 10)
        self.assertEqual(summary["分类数据量"], {"基础": 5, "EDB": 5})


class TestRows(IfindTestCase):
    def test_narrow_basic_data_table(self) -> None:
        data = {"tables": [{"thscode": "002230.SZ",
                            "table": {"ths_close_price_stock": [44.1]}}]}
        self.assertEqual(ifind.rows(data),
                         [{"thscode": "002230.SZ", "ths_close_price_stock": 44.1}])

    def test_date_series_expands_by_time(self) -> None:
        data = {"tables": [{"thscode": "002230.SZ",
                            "time": ["2024-01-02", "2024-01-03"],
                            "table": {"close": [10.0, 11.0], "volume": [100, 200]}}]}
        self.assertEqual(ifind.rows(data), [
            {"thscode": "002230.SZ", "time": "2024-01-02", "close": 10.0, "volume": 100},
            {"thscode": "002230.SZ", "time": "2024-01-03", "close": 11.0, "volume": 200},
        ])

    def test_column_only_table_without_time_key(self) -> None:
        """公告/问财/专题报表：只有 table 的并列列，没有 time 键（实测形状）。"""

        data = {"tables": [{"table": {
            "reportDate": ["2024-12-31", "2024-12-30"],
            "reportTitle": ["A 公告", "B 公告"],
            "seq": [4339070085, 4339070083],
        }}]}
        self.assertEqual(ifind.rows(data), [
            {"reportDate": "2024-12-31", "reportTitle": "A 公告", "seq": 4339070085},
            {"reportDate": "2024-12-30", "reportTitle": "B 公告", "seq": 4339070083},
        ])

    def test_edb_shape_broadcasts_single_id(self) -> None:
        """EDB：一个指标一个条目，id 只有 1 个元素但要与 time 等长广播。"""

        data = {"tables": [{"id": ["M001620253"], "time": ["2024-12-31", "2023-12-31"],
                            "value": ["95677.0", "91746.0"],
                            "rtime": ["2026-06-05", "2026-04-30"],
                            "index_name": ["GDP:人均", "GDP:人均"]}]}
        self.assertEqual(ifind.rows(data), [
            {"time": "2024-12-31", "id": "M001620253", "value": "95677.0",
             "rtime": "2026-06-05", "index_name": "GDP:人均"},
            {"time": "2023-12-31", "id": "M001620253", "value": "91746.0",
             "rtime": "2026-04-30", "index_name": "GDP:人均"},
        ])

    def test_trade_dates_tables_is_a_bare_dict(self) -> None:
        """交易日历的 tables 直接是 dict，不是列表（实测形状）。"""

        data = {"tables": {"time": ["2025-01-06", "2025-01-07"]}}
        self.assertEqual(ifind.rows(data), [{"time": "2025-01-06"}, {"time": "2025-01-07"}])

    def test_quote_entry_meta_keys_are_dropped(self) -> None:
        data = {"tables": [{"marketCategory": "1", "pricetype": 1, "thscode": "300033.SZ",
                            "time": ["2026-10-13 09:29:12"],
                            "table": {"latest": [197.0]}}]}
        self.assertEqual(ifind.rows(data),
                         [{"thscode": "300033.SZ", "time": "2026-10-13 09:29:12",
                           "latest": 197.0}])

    def test_missing_indicator_value_is_none(self) -> None:
        """某指标没有数据时（基础数据常见）给 None，而不是把整列塞进单元格。"""

        data = {"tables": [{"thscode": "002230.SZ",
                            "table": {"ths_pe_stock": [None]}}]}
        self.assertEqual(ifind.rows(data),
                         [{"thscode": "002230.SZ", "ths_pe_stock": None}])


class TestPayloadShapes(IfindTestCase):
    """请求体要跟手册第 5/7/10/14/35 页的 formData 对齐。"""

    def _capture(self, fn):
        patcher, calls = _patch_urlopen(
            lambda url, h, p: {"errorcode": 0, "tables": [], "dataVol": 0})
        with patcher:
            fn()
        return calls[-1]

    def test_basic_data_indipara(self) -> None:
        url, _, payload = self._capture(lambda: ifind.basic_data(
            "300033.SZ,600030.SH",
            "ths_open_price_stock;ths_stock_short_name_stock",
            "2025-01-13,100,2025-01-13;"))
        self.assertTrue(url.endswith("/api/v1/basic_data_service"))
        self.assertEqual(payload["indipara"], [
            {"indicator": "ths_open_price_stock", "indiparams": ["2025-01-13", "100", "2025-01-13"]},
            {"indicator": "ths_stock_short_name_stock"},
        ])

    def test_date_sequence_strips_dashes_in_dates(self) -> None:
        _, _, payload = self._capture(lambda: ifind.date_sequence(
            "AAPL.O", "ths_pre_close_uss", "100", "Days:Alldays,Fill:-1",
            "2025-01-01", "2025-01-13"))
        self.assertEqual(payload["startdate"], "20250101")
        self.assertEqual(payload["enddate"], "20250113")
        self.assertEqual(payload["functionpara"], {"Days": "Alldays", "Fill": "-1"})
        self.assertEqual(payload["indipara"], [{"indicator": "ths_pre_close_uss",
                                                "indiparams": ["100"]}])

    def test_report_query_splits_dates_from_functionpara(self) -> None:
        _, _, payload = self._capture(lambda: ifind.report_query(
            "300033.SZ", "beginrDate:2024-01-18;endrDate:2025-01-18;reportType:901",
            "reportDate:Y,thscode:Y"))
        self.assertEqual(payload["beginrDate"], "2024-01-18")
        self.assertEqual(payload["endrDate"], "2025-01-18")
        self.assertEqual(payload["functionpara"], {"reportType": "901"})
        self.assertEqual(payload["outputpara"], "reportDate:Y,thscode:Y")

    def test_edb_indicators_use_comma(self) -> None:
        _, _, payload = self._capture(lambda: ifind.edb(
            "M001620253;M002826938", "", "2024-01-18", "2025-01-18"))
        self.assertEqual(payload["indicators"], "M001620253,M002826938")


class TestReportPeriod(IfindTestCase):
    """报告期不能用"上一个已结束的季末"——要等法定披露截止日过了再取。"""

    def test_latest_period_waits_for_disclosure_deadline(self) -> None:
        # 10/13：9 月末已过，但三季报要 10/31 前才披露完 → 只能取中报
        self.assertEqual(ifind.latest_report_period("2026-10-13"), "20260630")
        # 11/01：三季报披露期已过
        self.assertEqual(ifind.latest_report_period("2026-11-01"), "20260930")
        # 5/01：一季报（4/30 截止）已披露，比上一年年报更新
        self.assertEqual(ifind.latest_report_period("2026-05-01"), "20260331")
        # 3/01：连上年年报都没出，最近的是上年三季报
        self.assertEqual(ifind.latest_report_period("2026-03-01"), "20250930")
        # 4/30 当天算"已到期"
        self.assertEqual(ifind.latest_report_period("2026-04-30"), "20260331")

    def test_prev_periods(self) -> None:
        self.assertEqual(ifind.prev_periods("20240930"), ("20231231", "20230930"))
        # 年末报告期：上年全年与上年同期退化成同一天，TTM 公式自动变成"本年全年"
        self.assertEqual(ifind.prev_periods("20241231"), ("20231231", "20231231"))


REVENUE = {"20240930": 2334720341.07, "20231231": 3564260219.05, "20230930": 2372398760.91}


def _flow_handler(missing: str = ""):
    """按请求里的报告期返回流量项；``missing`` 指定哪个报告期返回空。"""

    def handler(url, headers, payload):
        period = payload["indipara"][0]["indiparams"][0]
        # 交叉校验那次请求用的是 "交易日,100"，这里按营业收入的 TTM 口径应答
        if period not in REVENUE:
            names = [item["indicator"] for item in payload["indipara"]]
            return {"errorcode": 0, "tables": [{"thscode": "300033.SZ", "table": {
                name: [REVENUE["20240930"] + REVENUE["20231231"] - REVENUE["20230930"]]
                for name in names}}]}
        blank = period == missing
        table = {}
        for name in ifind.FLOW_INDICATORS:
            if blank:
                table[name] = [None]
            elif name == "ths_revenue_stock":
                table[name] = [REVENUE[period]]
            else:
                table[name] = [0.0]
        return {"errorcode": 0, "tables": [{"thscode": "300033.SZ", "table": table}]}

    return handler


class TestTTM(IfindTestCase):
    def test_ttm_formula(self) -> None:
        """TTM = 本期累计 + 上年全年 - 上年同期累计（三季报不是 12 个月）。"""

        patcher, _ = _patch_urlopen(_flow_handler(), handle_token=False)
        with patcher:
            result = ifind.ttm("300033.SZ", "20240930")
        self.assertEqual(len(result), 1)
        row = result[0]
        self.assertEqual(row["period"], "20240930")
        self.assertEqual(row["prev_year_end"], "20231231")
        self.assertEqual(row["prev_same_period"], "20230930")
        self.assertAlmostEqual(row["ths_revenue_stock"],
                               REVENUE["20240930"] + REVENUE["20231231"] - REVENUE["20230930"],
                               places=2)

    def test_ttm_request_count_does_not_scale_with_indicators(self) -> None:
        """请求数只和"要几个报告期"有关，与指标个数无关：5 个报告期 + 1 次交叉校验。"""

        patcher, calls = _patch_urlopen(_flow_handler())
        with patcher:
            ifind.ttm("300033.SZ", "20240930")
        data_calls = [c for c in calls if c[0].endswith("basic_data_service")]
        self.assertEqual(len(data_calls), 6)

    def test_cross_check_flags_mismatch_against_ths_own_ttm(self) -> None:
        """同花顺自带 TTM 与自算 TTM 不一致时要显式标记，不能静默采用。"""

        def handler(url, headers, payload):
            period = payload["indipara"][0]["indiparams"][0]
            if period not in REVENUE:      # 交叉校验那次请求，故意给个差 10% 的数
                names = [item["indicator"] for item in payload["indipara"]]
                return {"errorcode": 0, "tables": [{"thscode": "300033.SZ", "table": {
                    name: [1234.0] for name in names}}]}
            blank = period == ""
            table = {name: [None] if blank else [REVENUE[period] if
                     name == "ths_revenue_stock" else 0.0] for name in ifind.FLOW_INDICATORS}
            return {"errorcode": 0, "tables": [{"thscode": "300033.SZ", "table": table}]}

        patcher, _ = _patch_urlopen(handler)
        with patcher:
            row = ifind.ttm("300033.SZ", "20240930")[0]
        check = row["ttm_check"]["ths_or_ttm_stock"]
        self.assertTrue(check["mismatch"])
        self.assertAlmostEqual(check["同花顺"], 1234.0)

    def test_cross_check_passes_when_independent_ttm_agrees(self) -> None:
        patcher, _ = _patch_urlopen(_flow_handler())
        with patcher:
            row = ifind.ttm("300033.SZ", "20240930")[0]
        check = row["ttm_check"]["ths_or_ttm_stock"]
        self.assertFalse(check["mismatch"])
        self.assertAlmostEqual(check["相对差异"], 0.0, places=9)

    def test_ttm_is_blank_when_any_leg_is_missing(self) -> None:
        """缺任何一段就留空——不能拿"少一个季度"的数当 TTM 用。"""

        patcher, _ = _patch_urlopen(_flow_handler(missing="20231231"))
        with patcher:
            row = ifind.ttm("300033.SZ", "20240930")[0]
        self.assertIsNone(row["ths_revenue_stock"])


class TestSnapshotParamForms(IfindTestCase):
    """三口径的参数形态必须不同，传错会静默返回 null。"""

    def _call(self, fn):
        patcher, calls = _patch_urlopen(
            lambda url, h, p: {"errorcode": 0, "tables": [{"thscode": "300033.SZ",
                                                           "table": {}}], "dataVol": 0})
        with patcher:
            fn()
        # calls[0] 可能是 get_access_token；这里只看取数请求
        return [c for c in calls if c[0].endswith("basic_data_service")]

    def test_flow_uses_bare_period(self) -> None:
        calls = self._call(lambda: ifind.ttm("300033.SZ", "20240930"))
        self.assertEqual(calls[0][2]["indipara"][0]["indiparams"], ["20240930"])

    def test_stock_uses_period_comma_one(self) -> None:
        calls = self._call(lambda: ifind.latest_balance("300033.SZ", "20240930"))
        self.assertEqual(calls[0][2]["indipara"][0]["indiparams"], ["20240930", "1"])

    def test_market_uses_three_part_param(self) -> None:
        calls = self._call(lambda: ifind.market_snapshot("300033.SZ", "2026-10-12"))
        self.assertEqual(calls[0][2]["indipara"][0]["indiparams"],
                         ["2026-10-12", "100", "2026-10-12"])

    def test_snapshot_keeps_the_three_calibers_apart(self) -> None:
        def handler(url, headers, payload):
            names = [item["indicator"] for item in payload["indipara"]]
            table = {}
            for name in names:
                table[name] = [1.0 if name in ifind.FLOW_INDICATORS else 2.0]
            return {"errorcode": 0, "tables": [{"thscode": "300033.SZ", "table": table}]}

        patcher, _ = _patch_urlopen(handler)
        with patcher:
            row = ifind.snapshot("300033.SZ", period="20240930",
                                 trade_date="2026-10-12")[0]
        # ttm 组 = 自算的利润表指标 + 同花顺自带的 TTM 指标（同属 12 个月口径）
        self.assertEqual(set(row["ttm"]),
                         set(ifind.FLOW_INDICATORS) | set(ifind.TTM_INDICATORS))
        # 关键：TTM 组里不能混进资产负债表时点值，反过来也一样
        self.assertFalse(set(row["ttm"]) & set(ifind.STOCK_INDICATORS))
        self.assertFalse(set(row["latest"]) & set(ifind.FLOW_INDICATORS))
        self.assertFalse(set(row["market"]) & set(ifind.STOCK_INDICATORS))
        self.assertEqual(set(row["latest"]), set(ifind.STOCK_INDICATORS))
        self.assertEqual(set(row["market"]), set(ifind.MARKET_INDICATORS))
        self.assertEqual(row["period"], "20240930")
        self.assertEqual(row["trade_date"], "2026-10-12")


class TestQuarterMath(IfindTestCase):
    def test_quarter_before(self) -> None:
        self.assertEqual(ifind.quarter_before("20260630"), "20260331")
        self.assertEqual(ifind.quarter_before("20260930"), "20260630")
        # 一季报的"上一季"跨年，是上年年报
        self.assertEqual(ifind.quarter_before("20260331"), "20251231")

    def test_single_quarter_growth_uses_accumulated_differences(self) -> None:
        """单季同比必须先还原单季：直接拿累计值比，比出来的是"年初至今同比"。"""

        # 累计：本期 30、上一季 20 → 本季 10；上年同期 24、再上一季 16 → 去年同季 8
        legs = {"20260630": 30.0, "20260331": 20.0,
                "20251231": 40.0, "20250630": 24.0, "20250331": 16.0}

        def handler(url, headers, payload):
            period = payload["indipara"][0]["indiparams"][0]
            names = [item["indicator"] for item in payload["indipara"]]
            if period not in legs:      # 交叉校验那次
                return {"errorcode": 0, "tables": [{"thscode": "X", "table": {
                    n: [0.0] for n in names}}]}
            table = {n: [legs[period] if n == "ths_revenue_stock" else 0.0] for n in names}
            return {"errorcode": 0, "tables": [{"thscode": "X", "table": table}]}

        patcher, _ = _patch_urlopen(handler)
        with patcher:
            row = ifind.ttm("X", "20260630")[0]
        # 单季 10 / 去年同季 8 - 1 = 25%；若错用累计则会是 30/24-1 = 25%（本例恰好相同）
        self.assertAlmostEqual(row["growth"]["ths_revenue_stock"], 10.0 / 8.0 - 1.0)
        # TTM = 本期累计 + 上年全年 - 上年同期累计 = 30 + 40 - 24 = 46
        self.assertAlmostEqual(row["ths_revenue_stock"], 46.0)


class TestDerivedAndAdapter(IfindTestCase):
    def _snapshot_row(self, **overrides):
        base = {
            "thscode": "300033.SZ", "name": "同花顺",
            "period": "20260630", "trade_date": "2026-10-13",
            "ttm": {"ths_revenue_stock": 200.0, "ths_or_ttm_stock": 200.0,
                    "ths_operating_revenue_ttm_stock": 200.0,
                    "ths_gross_profit_stock": 160.0,
                    "ths_op_ttm_stock": 60.0, "ths_np_atoopc_stock": 50.0},
            "latest": {"ths_net_debt_stock": -100.0},
            "market": {"ths_close_price_stock": 20.0, "ths_total_shares_stock": 1e9},
            "growth": {"ths_revenue_stock": 0.25},
            "derived": {},
            "ttm_check": {},
        }
        base.update(overrides)
        return base

    def test_ratio_returns_none_instead_of_zero(self) -> None:
        self.assertIsNone(ifind._ratio(1.0, None))     # noqa: SLF001
        self.assertIsNone(ifind._ratio(None, 10.0))    # noqa: SLF001
        self.assertIsNone(ifind._ratio(1.0, 0))        # noqa: SLF001
        self.assertAlmostEqual(ifind._ratio(1.0, 4.0), 0.25)  # noqa: SLF001

    def test_revenue_denominator_prefers_total_operating_revenue(self) -> None:
        """营收分母必须优先用「营业总收入」：东方财富用「营业收入」会算出 403%。"""

        # 东方财富实测：营业收入 42.34 亿、营业总收入 197.17 亿、营业利润 170.69 亿
        derived = ifind._derived(  # noqa: SLF001
            {"ths_revenue_stock": 42.34e8, "ths_or_ttm_stock": 42.34e8,
             "ths_operating_revenue_ttm_stock": 197.17e8,
             "ths_op_ttm_stock": 170.69e8,
             "ths_gross_profit_stock": 36.28e8},
            {"ths_revenue_stock": 0.5869})
        self.assertEqual(derived["revenue_used"], "ths_operating_revenue_ttm_stock")
        self.assertAlmostEqual(derived["op_margin"], 170.69 / 197.17, places=4)
        self.assertEqual(derived["suspect"], [])

    def test_implausible_margin_is_blanked_and_flagged(self) -> None:
        """没有营业总收入可退时，403% 这种口径错配必须置空 + 标记，不能照单全收。"""

        derived = ifind._derived(  # noqa: SLF001
            {"ths_revenue_stock": 42.34e8, "ths_or_ttm_stock": 42.34e8,
             "ths_op_ttm_stock": 170.69e8, "ths_gross_profit_stock": 36.28e8},
            {})
        self.assertIsNone(derived["op_margin"])
        self.assertIn("op_margin", derived["suspect"])

    def test_net_debt_falls_back_to_debt_minus_cash(self) -> None:
        """同花顺不给净债务时用「带息债务 − 货币资金」兜底，并标明是算出来的。"""

        row = self._snapshot_row(
            latest={"ths_net_debt_stock": None,
                    "ths_interest_bearing_debt_stock": 9000.69e8,
                    "ths_currency_fund_stock": 5432.72e8})
        data = ifind.to_metrics(row, fx=7.0)
        self.assertTrue(data["net_debt_derived"])
        self.assertAlmostEqual(data["net_debt"], (9000.69e8 - 5432.72e8) / 7.0 / 1e9)

        given = ifind.to_metrics(
            self._snapshot_row(latest={"ths_net_debt_stock": -100.0}), fx=7.0)
        self.assertFalse(given["net_debt_derived"])

    def test_adapter_matches_westock_shape(self) -> None:
        """换算成美元十亿 + 小数，字段名与 westock.fundamentals 一致。"""

        row = self._snapshot_row(derived={"gross_margin": 0.8, "op_margin": 0.3,
                                          "revenue_growth_yoy": 0.25})
        data = ifind.to_metrics(row, fx=7.0, fx_as_of="2026-10-13", fx_live=True)
        westock_keys = {
            "code", "name", "currency", "price", "market_cap_b", "ltm_revenue",
            "gross_margin", "growth", "op_margin", "shares_outstanding", "net_debt",
            "fx", "fx_as_of", "fx_live",
        }
        self.assertTrue(westock_keys.issubset(data))
        # 200 元 / 7 / 1e9；市值 = 20 元 × 10 亿股 / 7 / 1e9 = 2.857... 十亿美元
        self.assertAlmostEqual(data["ltm_revenue"], 200.0 / 7.0 / 1e9)
        self.assertAlmostEqual(data["market_cap_b"], 20.0 * 1e9 / 7.0 / 1e9)
        self.assertAlmostEqual(data["shares_outstanding"], 1.0)
        self.assertAlmostEqual(data["net_debt"], -100.0 / 7.0 / 1e9)
        # 市值是"交易日收盘价 × 交易日总股本"，与报告期无关
        self.assertEqual(data["period"], "20260630")
        self.assertEqual(data["trade_date"], "2026-10-13")

    def test_adapter_survives_missing_groups(self) -> None:
        data = ifind.to_metrics({"thscode": "X"}, fx=7.0)
        self.assertIsNone(data["ltm_revenue"])
        self.assertIsNone(data["market_cap_b"])
        self.assertIsNone(data["net_debt"])

    def test_quality_label_flags_ttm_mismatch(self) -> None:
        clean = ifind.quality_label({"period": "20260630", "fx": 7.0, "ttm_check": {}})
        self.assertIn("20260630", clean)
        self.assertNotIn("需复核", clean)
        flagged = ifind.quality_label({
            "period": "20260630", "fx": 7.0,
            "ttm_check": {"ths_or_ttm_stock": {"mismatch": True}}})
        self.assertIn("需复核", flagged)


if __name__ == "__main__":
    unittest.main()
