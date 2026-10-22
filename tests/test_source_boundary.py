import pathlib
import unittest


class SourceBoundaryTests(unittest.TestCase):
    def test_agent_has_no_legacy_data_adapters(self):
        root = pathlib.Path(__file__).resolve().parent.parent
        for rel in (
            "comps_agent/westock.py",
            "comps_agent/ifind.py",
            "comps_agent/web.py",
            "comps_agent/live_data.py",
        ):
            self.assertFalse((root / rel).exists(), rel)

    def test_tools_have_no_legacy_names(self):
        from comps_agent import tools

        names = {tool.name for tool in tools.all_tools()}
        self.assertFalse(
            names
            & {
                "cn_fundamentals",
                "ifind_fundamentals",
                "us_fundamentals",
                "web_search",
                "fx_rate",
            }
        )
