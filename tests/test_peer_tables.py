import unittest

from comps_agent.peer_tables import build_peer_structure, build_peer_tables


class PeerTableTests(unittest.TestCase):
    def setUp(self):
        self.calculated = {
            "metrics": {
                "rows": [
                    {
                        "ticker": "600704.SH",
                        "name": "物产中大",
                        "market_cap": 3.7,
                        "ev": 7.5,
                        "ltm_revenue": 87.88,
                        "gross_margin": 2.2,
                        "growth": -2.3,
                        "op_margin": 1.2,
                        "ev_revenue": 0.1,
                        "ev_gross_profit": 3.9,
                        "rule_of_40": -1.0,
                        "pe": 7.0,
                        "pb": 0.61,
                        "industry": "交通运输",
                        "ev_multiple_applicable": True,
                    },
                    {
                        "ticker": "600153.SH",
                        "name": "建发股份",
                        "market_cap": 3.7,
                        "ev": 16.4,
                        "ltm_revenue": 103.9,
                        "gross_margin": 5.6,
                        "growth": 0.3,
                        "op_margin": 1.2,
                        "ev_revenue": 0.2,
                        "ev_gross_profit": 2.8,
                        "rule_of_40": 1.5,
                        "pe": -2.3,
                        "pb": 0.60,
                        "industry": "交通运输",
                        "ev_multiple_applicable": True,
                    },
                ],
                "core_median": {
                    "ev_revenue": 0.1,
                    "ev_gross_profit": 3.4,
                    "rule_of_40": 0.3,
                },
                "all_median": {
                    "ev_revenue": 0.1,
                    "ev_gross_profit": 3.4,
                    "rule_of_40": 0.3,
                },
                "pe_stat": {"n": 2, "median": 2.4},
                "pb_stat": {"n": 2, "median": 0.61},
            },
            "companies": [
                {
                    "ticker": "600704.SH",
                    "name": "物产中大",
                    "industry": "交通运输",
                    "notes": "智慧供应链集成服务",
                },
                {
                    "ticker": "600153.SH",
                    "name": "建发股份",
                    "industry": "交通运输",
                    "notes": "供应链运营及房地产开发",
                },
            ],
            "missing_fx": [],
        }

    def test_builds_required_tables(self):
        out = build_peer_tables(self.calculated)
        self.assertIn("scope_table", out)
        self.assertIn("valuation_table", out)
        self.assertIn("operating_table", out)
        self.assertIn("data_quality_table", out)
        self.assertIn("物产中大", out["valuation_table"])
        self.assertIn("0.1x", out["valuation_table"])
        self.assertEqual(len(out["tables"]["valuation"]), 2)

    def test_marks_negative_pe_as_quality_warning(self):
        out = build_peer_tables(self.calculated)
        warnings = out["tables"]["data_quality"][1]["warnings"]
        self.assertTrue(any("PE" in item for item in warnings))

    def test_builds_fixed_architecture_sections(self):
        tables = build_peer_tables(self.calculated)
        out = build_peer_structure(self.calculated, tables)
        self.assertIn("value_chain", out["sections"])
        self.assertIn("data_quality", out["sections"])
        self.assertIn("## 行业价值链与商业模式", out["markdown"])
        self.assertIn("## 综合定位", out["markdown"])
