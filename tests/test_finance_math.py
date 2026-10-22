import unittest

from comps_agent.finance_math import (
    build_comps_dataset,
    calculate_comps,
    latest_report_period,
    latest_single_quarter,
    ttm_from_periods,
)


def company(role, code, industry, scale=1.0):
    def values(multiplier):
        return {
            "revenue": 110e9 * scale * multiplier,
            "gross_profit": 66e9 * scale * multiplier,
            "op_profit": 22e9 * scale * multiplier,
            "net_profit": 11e9 * scale * multiplier,
        }

    return {
        "role": role,
        "code": code,
        "name": code,
        "currency": "CNY",
        "period": "20260630",
        "trade_date": "2026-10-21",
        "periods": {
            "20260630": values(1.0),
            "20260331": values(50 / 110),
            "20251231": {
                "revenue": 200e9 * scale,
                "gross_profit": 120e9 * scale,
                "op_profit": 40e9 * scale,
                "net_profit": 20e9 * scale,
            },
            "20250630": {
                "revenue": 100e9 * scale,
                "gross_profit": 55e9 * scale,
                "op_profit": 20e9 * scale,
                "net_profit": 10e9 * scale,
            },
            "20250331": {
                "revenue": 45e9 * scale,
                "gross_profit": 25e9 * scale,
                "op_profit": 9e9 * scale,
                "net_profit": 4.5e9 * scale,
            },
        },
        "balance": {
            "total_assets": 300e9 * scale,
            "total_liabilities": 100e9 * scale,
            "cash": 30e9 * scale,
            "interest_bearing_debt": 50e9 * scale,
            "net_debt": 20e9 * scale,
        },
        "market": {"close": 10.0, "shares": 20e9 * scale},
        "industry": industry,
    }


class FinanceMathTests(unittest.TestCase):
    def test_ttm_uses_current_plus_last_year_minus_prior_same_period(self):
        value = ttm_from_periods(
            {
                "20260630": 26.46,
                "20251231": 60.29,
                "20250630": 17.79,
            },
            "20260630",
        )
        self.assertAlmostEqual(value, 68.96)

    def test_ttm_missing_leg_returns_none(self):
        self.assertIsNone(ttm_from_periods({"20260630": 26.46}, "20260630"))

    def test_latest_single_quarter_subtracts_previous_quarter(self):
        value = latest_single_quarter(
            {
                "20260630": 110.0,
                "20260331": 50.0,
            },
            "20260630",
        )
        self.assertEqual(value, 60.0)

    def test_latest_report_period_waits_for_disclosure_deadline(self):
        self.assertEqual(latest_report_period("2026-10-13"), "20260630")
        self.assertEqual(latest_report_period("2026-11-01"), "20260930")
        self.assertEqual(latest_report_period("2026-05-01"), "20260331")
        self.assertEqual(latest_report_period("2026-03-01"), "20250930")

    def test_build_dataset_converts_and_calculates(self):
        dataset = build_comps_dataset(
            [company("target", "300033.SZ", "计算机")],
            {"CNY": {"rate": 1.0, "date": "2026-10-21"}},
        )
        row = dataset["rows"][0]
        self.assertAlmostEqual(row["ltm_revenue"], 210.0)
        self.assertAlmostEqual(row["gross_margin"], 131 / 210)
        self.assertAlmostEqual(row["op_margin"], 0.2)
        self.assertAlmostEqual(row["growth"], 60 / 55 - 1)
        self.assertAlmostEqual(row["market_cap"], 200.0)
        self.assertAlmostEqual(row["ev"], 220.0)

    def test_calculate_comps_returns_analysis_input_and_metrics(self):
        dataset = build_comps_dataset(
            [
                company("target", "300033.SZ", "计算机"),
                company("peer", "300059.SZ", "计算机", scale=0.5),
            ],
            {"CNY": {"rate": 1.0, "date": "2026-10-21"}},
        )
        result = calculate_comps(dataset)
        self.assertEqual(len(result["analysis_input"].companies), 2)
        self.assertAlmostEqual(
            result["analysis_input"].companies[0].ev_revenue, 220 / 210
        )
        self.assertEqual(result["metrics"]["rows"][0]["ev_revenue"], 1.0)

    def test_financial_peer_is_kept_but_ev_excluded(self):
        dataset = build_comps_dataset(
            [
                company("target", "300033.SZ", "计算机"),
                company("peer", "600030.SH", "非银金融", scale=0.5),
            ],
            {"CNY": {"rate": 1.0, "date": "2026-10-21"}},
        )
        result = calculate_comps(dataset)
        peer = result["analysis_input"].companies[1]
        self.assertEqual(peer.financial_sector, "金融（子行业未细化）")
        self.assertFalse(peer.ev_multiple_applicable)
        self.assertAlmostEqual(
            peer.ev_revenue, 110 / 105, places=6
        )
        self.assertEqual(result["metrics"]["rows"][1]["ev_revenue"], 1.0)

    def test_missing_fx_marks_cross_currency_multiples_missing(self):
        dataset = build_comps_dataset(
            [company("target", "300033.SZ", "计算机")],
            {},
        )
        self.assertIsNone(dataset["rows"][0]["market_cap"])
        self.assertIn("CNY", dataset["missing_fx"])
