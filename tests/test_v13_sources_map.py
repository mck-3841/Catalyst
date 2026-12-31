"""Tests for Catalyst v1.3: Sources coverage map, Briefing-on-Today, and spinner removal."""
import ast
import re
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

import config
import sources_map


class TestSourcesMapData(unittest.TestCase):
    def test_live_sources_yaml_counts_and_zero_orphans(self):
        data = sources_map.build_coverage_data()
        self.assertEqual(data["total_sources"], 103)
        self.assertEqual(data["total_categories"], 32)
        self.assertEqual(data["news_count"], 81)
        self.assertEqual(data["research_count"], 22)
        pillar_names = [p["name"] for p in data["pillars"]]
        self.assertEqual(len(pillar_names), 7)
        self.assertNotIn("Other", pillar_names)

    def test_single_category_pillars_flagged(self):
        data = sources_map.build_coverage_data()
        by_name = {p["name"]: p for p in data["pillars"]}
        self.assertTrue(by_name["Central Banks"]["single_category"])
        self.assertTrue(by_name["Research & Think Tanks"]["single_category"])
        self.assertFalse(by_name["Markets & Banking"]["single_category"])

    def test_disabled_sources_excluded_and_unknown_category_fallback(self):
        sample = [
            {"name": "Active News", "category": "Brand New Cat", "type": "news",
             "feed_url": "https://example.com/rss.xml", "enabled": True},
            {"name": "Hidden Source", "category": "Central Banks", "type": "news",
             "feed_url": "https://example.com/off.xml", "enabled": False},
        ]
        data = sources_map.build_coverage_data(sample)
        self.assertEqual(data["total_sources"], 1)
        self.assertEqual(data["pillars"][0]["name"], "Other")
        self.assertEqual(data["pillars"][0]["categories"][0]["sources"][0]["name"], "Active News")

    def test_no_ingestion_badges_or_mechanics_exposed(self):
        data = sources_map.build_coverage_data()
        for p in data["pillars"]:
            for c in p["categories"]:
                for s in c["sources"]:
                    self.assertNotIn("kind", s)
                    self.assertNotIn("stale_days", s)
                    self.assertNotIn("feed_url", s)
        js = sources_map._COMPONENT_JS
        self.assertNotIn("API handler", js)
        self.assertNotIn("Ingestion", js)
        self.assertNotIn('"API"', js)

    def test_site_url_safety_and_overrides(self):
        self.assertEqual(sources_map.site_url("https://api.stlouisfed.org/fred/series"), "https://fred.stlouisfed.org/")
        self.assertEqual(sources_map.site_url("https://api.bls.gov/publicAPI/v2/"), "https://www.bls.gov/")
        self.assertEqual(sources_map.site_url("https://www.federalreserve.gov/feeds/press_all.xml"),
                         "https://www.federalreserve.gov/")
        self.assertEqual(sources_map.site_url("https://news.google.com/rss/search?q=fed", "Federal Reserve (SLOOS)"),
                         "https://www.federalreserve.gov/")
        self.assertEqual(sources_map.site_url("javascript:alert(1)"), "")
        self.assertEqual(sources_map.site_url("file:///etc/passwd"), "")

    def test_component_registers_cleanly(self):
        comp = sources_map._get_component()
        self.assertTrue(callable(comp))


class TestAppV13Invariants(unittest.TestCase):
    def test_all_cache_data_decorators_disable_spinner(self):
        src = (REPO / "app.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        found = 0
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef):
                for dec in node.decorator_list:
                    if isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute) and dec.func.attr == "cache_data":
                        found += 1
                        kw = {k.arg: k.value for k in dec.keywords}
                        self.assertIn("show_spinner", kw, f"{node.name} missing show_spinner=False")
                        self.assertIsInstance(kw["show_spinner"], ast.Constant)
                        self.assertIs(kw["show_spinner"].value, False, f"{node.name} must set show_spinner=False")
        self.assertGreaterEqual(found, 4)

    def test_tabs_swapped_and_guardrails_intact(self):
        app_src = (REPO / "app.py").read_text(encoding="utf-8")
        self.assertIn('"Sources"', app_src)
        self.assertNotIn('if _open("Briefing"):', app_src)
        self.assertIn('if _open("Sources"):', app_src)
        self.assertIn('NO_FILTER_TABS = {"About", "Sources", "Search"}', app_src)

        gp_src = (REPO / "guest_pages.py").read_text(encoding="utf-8")
        self.assertIn("Alexander McKeon", gp_src)
        self.assertIn("write_briefing_fn", gp_src)

        # No emojis in any modified/added file
        emoji_re = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]")
        for fname in ("sources_map.py", "app.py", "guest_pages.py"):
            text = (REPO / fname).read_text(encoding="utf-8")
            self.assertIsNone(emoji_re.search(text), f"Emoji found in {fname}")


if __name__ == "__main__":
    unittest.main()


class TestV13OptimizerFixes(unittest.TestCase):
    def test_coverage_cache_hits_and_invalidates(self):
        from unittest.mock import patch
        sources_map._COVERAGE_CACHE["key"] = None
        sources_map._COVERAGE_CACHE["data"] = None
        with patch.object(config, "load_sources", wraps=config.load_sources) as spy:
            first = sources_map.build_coverage_data()
            second = sources_map.build_coverage_data()
            self.assertIs(first, second)
            self.assertEqual(spy.call_count, 1)
            # Simulate file change via cache key mismatch
            sources_map._COVERAGE_CACHE["key"] = ("stale", 0, 0)
            third = sources_map.build_coverage_data()
            self.assertEqual(spy.call_count, 2)
            self.assertEqual(third["total_sources"], 103)

    def test_on_filter_source_change_callback_and_single_rerun(self):
        from unittest.mock import patch
        fake_state = {"sources_coverage_map": {"filter_source": {"name": "Brookings Institution", "type": "research"}}}
        with patch("streamlit.session_state", fake_state):
            sources_map._on_filter_source_change()
        self.assertEqual(fake_state["_jump_to_source"], {"name": "Brookings Institution", "type": "research"})

        app_src = (REPO / "app.py").read_text(encoding="utf-8")
        # default_start defined before _jump, full filter reset present, no double rerun in Sources tab
        self.assertLess(app_src.index("default_start = date.today()"), app_src.index('_jump = st.session_state.pop("_jump_to_source"'))
        self.assertIn('"f_dates": (default_start, date.today()), "f_min": 1, "f_skipped": False', app_src)
        self.assertIn('st.session_state["q_head"] = ""', app_src)
        src_block = app_src[app_src.index('if _open("Sources"):'):app_src.index('if _open("Stories"):')]
        self.assertNotIn("st.rerun()", src_block)
