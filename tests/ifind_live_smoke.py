"""同花顺接口**真实**联调冒烟（需要联网 + 有效 refresh_token，会消耗数据量配额）。

不是单元测试，不参与 ``unittest discover``：日常回归用 ``test_ifind.py``（全离线）。
这个脚本用来在换账号 / 续期 refresh_token / 接口改版后，一次性确认 9 个工具仍可用。

    .venv/bin/python tests/ifind_live_smoke.py

每条检查都走工具注册表，所以同时验证了审计日志。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from comps_agent import ifind, tools  # noqa: E402


def check(label: str, tool: str, expect: str = "", **kwargs) -> bool:
    outcome = tools.call(tool, **kwargs)
    if not outcome.get("ok"):
        print(f"FAIL {label:26s} {outcome.get('error')}")
        return False
    result = outcome["result"]
    blob = json.dumps(result, ensure_ascii=False)
    if expect and expect not in blob:
        print(f"FAIL {label:26s} 返回值里没有 {expect!r}: {blob[:160]}")
        return False
    print(f"OK   {label:26s} {blob[:150]}")
    return True


def main() -> int:
    if not ifind.available():
        print("缺少 IFIND_REFRESH_TOKEN，跳过真实联调。获取方式见 .env.example。")
        return 0

    print("access_token 前 24 位:", ifind.access_token()[:24] + "...")
    results = [
        check("ifind_fundamentals", "ifind_fundamentals",
              "ttm", codes="300033.SZ,600030.SH", period="20240930"),
        check("ifind_basic_data", "ifind_basic_data", "ths_revenue_stock",
              codes="300033.SZ", indicators="ths_revenue_stock", params="20240930"),
        check("ifind_series", "ifind_series", "time", codes="300033.SZ",
              indicators="ths_close_price_stock", params="100",
              globalparam="Days:Tradedays,Fill:Previous", begin="2026-09-01", end="2026-09-05"),
        check("ifind_quotes", "ifind_quotes", "close", codes="300033.SZ",
              indicators="close", params="CPS:2", begin="2026-09-01", end="2026-09-03"),
        check("ifind_realtime", "ifind_realtime", "latest",
              codes="300033.SZ", indicators="latest"),
        check("ifind_edb", "ifind_edb", "value", indicators="M001620253",
              begin="2020-01-01", end="2025-01-01"),
        check("ifind_wencai", "ifind_wencai", "股票", query="低市盈率", limit=3),
        check("ifind_block", "ifind_block", "p03291_f002",
              blockname="001005260", date="2025-01-13", limit=3),
        check("ifind_notices", "ifind_notices", "reportTitle", codes="300033.SZ",
              begin="2024-12-01", end="2024-12-31", report_type="901", limit=2),
    ]

    print("\n本次配额消耗（按手册三分类）:",
          json.dumps(ifind.usage()["分类数据量"], ensure_ascii=False))

    print("\n=== 三口径快照（人工核对用，金额单位：亿元）===")
    for row in ifind.snapshot("300033.SZ", period=ifind.latest_report_period()):
        print(f"{row['thscode']} {row['name']}  报告期={row['period']}"
              f"  交易日={row['trade_date']}")
        for name, value in row["ttm"].items():
            text = "n/a" if value is None else f"{value / 1e8:.2f}"
            print(f"   [TTM  ] {name:32s} {text}")
        for name, value in row["latest"].items():
            text = "n/a" if value is None else f"{value / 1e8:.2f}"
            print(f"   [时点 ] {name:32s} {text}")
        for name, value in row["market"].items():
            print(f"   [交易日] {name:32s} {value}")
        for name, item in (row.get("ttm_check") or {}).items():
            flag = "!! 不一致" if item["mismatch"] else "一致"
            print(f"   [校验 ] {item['指标']:28s} 自算={item['自算'] / 1e8:.4f} 亿 "
                  f"同花顺={item['同花顺'] / 1e8:.4f} 亿 相对差异="
                  f"{item['相对差异'] * 100:.4f}% {flag}")

    failed = results.count(False)
    print(f"\n{len(results) - failed}/{len(results)} 通过")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
