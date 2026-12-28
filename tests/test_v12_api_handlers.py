"""Offline unit tests for Catalyst v1.2 API handlers, sources.yaml, README, and About page."""
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

TMP = tempfile.mkdtemp(prefix="catalyst_v12_unit_")
os.environ["CATALYST_DATA_DIR"] = TMP
shutil.copy(REPO / "sources.yaml", Path(TMP) / "sources.yaml")
shutil.copy(REPO / "settings.yaml", Path(TMP) / "settings.yaml")

import apisources  # noqa: E402
import config  # noqa: E402
import db  # noqa: E402
import fetch  # noqa: E402
import guest_pages  # noqa: E402
import health  # noqa: E402
import sources_file  # noqa: E402


class _FakeResp:
    def __init__(self, status_code=200, body=b"", headers=None, url=""):
        self.status_code = status_code
        self.content = body if isinstance(body, (bytes, bytearray)) else body.encode("utf-8")
        self.headers = headers or {}
        self.url = url

    @property
    def text(self):
        return self.content.decode("utf-8", errors="replace")


def _csv_rows(rows):
    header = "REF_AREA,TIME_PERIOD,ENERGY_PRODUCT,FLOW_BREAKDOWN,UNIT_MEASURE,OBS_VALUE,ASSESSMENT_CODE"
    lines = [header] + [",".join(str(x) for x in r) for r in rows]
    return ("\n".join(lines) + "\n").encode("utf-8")


SAMPLE_ERS_HTML = """<!doctype html><html><body>
<header>Updated: 01/01/1999</header>
<main>
  <script>var ignored = "Consumer Price Index for Food";</script>
  <style>.x { color: red; }</style>
  <noscript>ignored noscript</noscript>
  <h1>Food Price Outlook - Summary Findings</h1>
  <p>Updated: 12/23/2026</p>
  <p>This page summarizes the December 2026 Food Price Outlook forecasts, which incorporate the November 2026 CPI and PPI numbers.</p>
  <h2>Consumer Price Index for Food (not seasonally adjusted)</h2>
  <p>The CPI for all food increased 0.3 percent from October 2026 to November 2026. Food prices were 3.4 percent higher YoY.</p>
  <p>The food-at-home CPI increased 0.2 percent from October 2026 to November 2026 and was 3.1 percent higher YoY.</p>
  <h2>Producer Price Index for Food (not seasonally adjusted)</h2>
  <p>A PPI resembles a CPI in that a PPI reflects price changes over time. Generic methodology text skipped.</p>
  <h3>PPI Forecasts for 13 Farm-level and Wholesale-level Categories</h3>
  <p>Farm-level cattle prices fell 6.0 percent from October 2026 to November 2026 and were 9.2 percent lower YoY.</p>
  <p>Farm-level milk prices increased 7.4 percent from October 2026 to November 2026 and were 9.0 percent higher YoY.</p>
  <p>We’d welcome your feedback!</p>
</main>
</body></html>
"""


class TestV12RegistrationAndPolicy(unittest.TestCase):
    def test_allowed_hosts_added(self):
        for host in ("data360api.worldbank.org", "www.ers.usda.gov", "ers.usda.gov", "www.jodidata.org", "jodidata.org"):
            self.assertIn(host, apisources.ALLOWED_HOSTS)

    def test_handlers_registered(self):
        self.assertEqual(len(apisources.HANDLERS), 13)
        for kind in ("worldbank_data360", "ers_fpo", "jodi_oil"):
            self.assertIn(kind, apisources.HANDLERS)

    def test_sources_yaml_counts_and_guardrails(self):
        all_sf = sources_file.list_sources(REPO / "sources.yaml")
        self.assertEqual(len(all_sf), 103)
        self.assertEqual(sum(1 for s in all_sf if s["enabled"]), 103)
        self.assertEqual(sum(1 for s in all_sf if not s["enabled"]), 0)

        enabled_cfg = config.load_sources()
        self.assertEqual(len(enabled_cfg), 103)
        self.assertEqual(sum(1 for s in enabled_cfg if s["kind"]), 11)

        names = {s["name"] for s in all_sf}
        kinds = {s["kind"] for s in all_sf if s["kind"]}
        self.assertNotIn("sec_8k", kinds)
        self.assertNotIn("Tax Foundation", names)
        self.assertIn("fred", kinds)
        self.assertNotIn("FRED Blog", names)

        wb = next(s for s in enabled_cfg if s["kind"] == "worldbank_data360")
        self.assertEqual(wb["stale_days"], 90)
        self.assertEqual(wb["max_items"], 6)

    def test_about_and_readme_guardrails(self):
        about = guest_pages.about_html()
        self.assertIn("103 enabled public feeds and data sources", about)
        self.assertIn("11 custom data-source handlers", about)
        self.assertIn("Alexander McKeon", about)
        self.assertIn(
            "I was tired of seeing the same headlines across the major financial news outlets and wanted a more specialized, quick way to get news I would otherwise not see.",
            about,
        )
        self.assertNotIn("Built by", about)

        readme = (REPO / "README.md").read_text(encoding="utf-8")
        self.assertIn("103 enabled", readme)
        self.assertIn("11 enabled custom data-source handlers", readme)
        self.assertIn("worldbank_data360", readme)
        self.assertIn("ers_fpo", readme)
        self.assertIn("jodi_oil", readme)
        self.assertNotIn("Built by", readme)
        # Ensure no 4-byte emoji characters in modified files
        for rel in ("README.md", "guest_pages.py", "apisources.py", "sources.yaml"):
            txt = (REPO / rel).read_text(encoding="utf-8")
            self.assertFalse(any(ord(ch) > 0x1F000 for ch in txt), f"Emoji found in {rel}")


class TestWorldBankData360(unittest.TestCase):
    def test_valid_payload_and_skips_invalid_rows(self):
        payload = {
            "value": [
                {
                    "series_description": {
                        "name": "International Debt Statistics",
                        "database_id": "WB_IDS",
                        "date_last_update": "2026-11-13",
                        "periodicity": "Annual",
                        "definition_long": "Comprehensive external debt statistics. " * 12,
                    },
                    "metadata_information": {"producers": [{"name": "World Bank DECDG"}]},
                },
                {"series_description": {"name": "Bad Date", "database_id": "WB_BAD", "date_last_update": "2026-13-99"}},
                {"series_description": {"name": "Missing ID", "database_id": "", "date_last_update": "2026-11-01"}},
                {"series_description": {"name": "Bad ID chars", "database_id": "../evil", "date_last_update": "2026-11-01"}},
                {
                    "series_description": {
                        "name": "International Debt Statistics",
                        "database_id": "WB_IDS",
                        "date_last_update": "2026-11-13",
                    }
                },
            ]
        }
        captured = {}

        def fake_post(url, body, **kw):
            captured["url"] = url
            captured["body"] = body
            captured["kw"] = kw
            return _FakeResp(200, json.dumps(payload), url=url)

        with mock.patch.object(apisources.netsafe, "post", side_effect=fake_post):
            entries = apisources.worldbank_data360({"max_items": 4})

        self.assertEqual(captured["body"]["filter"], "type eq 'dataset'")
        self.assertEqual(captured["body"]["top"], 4)
        self.assertEqual(captured["kw"]["max_bytes"], 512 * 1024)
        self.assertEqual(len(entries), 1)
        e = entries[0]
        self.assertEqual(e["guid"], "wb-data360:WB_IDS:2026-11-13")
        self.assertEqual(e["title"], "World Bank Data360 updated: International Debt Statistics")
        self.assertEqual(e["link"], "https://data360.worldbank.org/en/dataset/WB_IDS?updated=2026-11-13")
        self.assertEqual(e["published"], "2026-11-13T12:00:00Z")
        self.assertIn("Annual", e["summary"])
        self.assertIn("World Bank DECDG", e["summary"])
        self.assertIn("...", e["summary"])
        self.assertTrue(e["no_article"])

    def test_missing_value_list_raises(self):
        with mock.patch.object(apisources.netsafe, "post", return_value=_FakeResp(200, '{"unexpected": []}') ):
            with self.assertRaises(apisources.ApiError):
                apisources.worldbank_data360({"max_items": 6})

    def test_bad_json_raises(self):
        with mock.patch.object(apisources.netsafe, "post", return_value=_FakeResp(200, "not-json")):
            with self.assertRaises(apisources.ApiError):
                apisources.worldbank_data360({"max_items": 6})


class TestErsFpo(unittest.TestCase):
    def test_parses_cpi_and_ppi(self):
        with mock.patch.object(apisources.netsafe, "get", return_value=_FakeResp(200, SAMPLE_ERS_HTML)):
            entries = apisources.ers_fpo({"max_items": 2})
        self.assertEqual(len(entries), 2)
        cpi, ppi = entries
        self.assertEqual(cpi["guid"], "ers-fpo:cpi:2026-12-23")
        self.assertEqual(ppi["guid"], "ers-fpo:ppi:2026-12-23")
        self.assertNotEqual(cpi["link"], ppi["link"])
        self.assertEqual(cpi["published"], "2026-12-23T15:00:00Z")
        self.assertIn("0.3 percent", cpi["summary"])
        self.assertNotIn("ignored", cpi["summary"])
        self.assertIn("cattle prices fell 6.0 percent", ppi["summary"])
        self.assertNotIn("feedback", ppi["summary"].lower())

    def test_missing_ppi_still_emits_cpi(self):
        html_no_ppi = SAMPLE_ERS_HTML.split("<h2>Producer Price Index")[0] + "</main></body></html>"
        with mock.patch.object(apisources.netsafe, "get", return_value=_FakeResp(200, html_no_ppi)):
            entries = apisources.ers_fpo({"max_items": 2})
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["guid"], "ers-fpo:cpi:2026-12-23")

    def test_missing_date_or_cpi_raises(self):
        with mock.patch.object(apisources.netsafe, "get", return_value=_FakeResp(200, "<main><p>Consumer Price Index for Food</p><p>x</p></main>")):
            with self.assertRaises(apisources.ApiError):
                apisources.ers_fpo({"max_items": 2})
        with mock.patch.object(apisources.netsafe, "get", return_value=_FakeResp(200, "<main><p>Updated: 12/23/2026</p><p>No CPI heading here.</p></main>")):
            with self.assertRaises(apisources.ApiError):
                apisources.ers_fpo({"max_items": 2})


class TestJodiOil(unittest.TestCase):
    def setUp(self):
        cache = Path(TMP) / apisources.JODI_CACHE_FILE
        if cache.exists():
            cache.unlink()

    def test_matched_panel_lag_304_cache_and_health(self):
        csv_bytes = _csv_rows([
            # Sept 2026: US, SA, RU report production
            ("US", "2026-09", "CRUDEOIL", "INDPROD", "KBD", 13000, 1),
            ("SA", "2026-09", "CRUDEOIL", "INDPROD", "KBD", 9000, 1),
            ("RU", "2026-09", "CRUDEOIL", "INDPROD", "KBD", 9500, 1),
            # Oct 2026: only US, SA report (RU missing -> must NOT look like -9500 drop!)
            ("US", "2026-10", "CRUDEOIL", "INDPROD", "KBD", 13100, 1),
            ("SA", "2026-10", "CRUDEOIL", "INDPROD", "KBD", 9100, 1),
            ("RU", "2026-10", "CRUDEOIL", "INDPROD", "KBD", "x", 1),
            # Refinery intake
            ("US", "2026-09", "CRUDEOIL", "REFINOBS", "KBD", 16000, 1),
            ("US", "2026-10", "CRUDEOIL", "REFINOBS", "KBD", 16200, 1),
            # Imports & exports
            ("US", "2026-09", "CRUDEOIL", "TOTIMPSB", "KBD", 6000, 1),
            ("US", "2026-10", "CRUDEOIL", "TOTIMPSB", "KBD", 6100, 1),
            ("US", "2026-09", "CRUDEOIL", "TOTEXPSB", "KBD", 4000, 1),
            ("US", "2026-10", "CRUDEOIL", "TOTEXPSB", "KBD", 4050, 1),
            # Non-matching product/unit ignored
            ("US", "2026-10", "GASDIES", "INDPROD", "KBD", 99999, 1),
            ("US", "2026-10", "CRUDEOIL", "INDPROD", "KBBL", 99999, 1),
        ])
        calls = []

        def fake_get(url, headers=None, **kw):
            calls.append((url, dict(headers or {}), kw.get("max_bytes")))
            if headers and headers.get("If-Modified-Since") == "Mon, 21 Dec 2026 09:49:49 GMT":
                return _FakeResp(304, b"", {}, url=url)
            return _FakeResp(
                200,
                csv_bytes,
                {"Last-Modified": "Mon, 21 Dec 2026 09:49:49 GMT", "ETag": '"abc123"'},
                url=url,
            )

        with mock.patch.object(apisources.netsafe, "get", side_effect=fake_get):
            e1 = apisources.jodi_oil({"max_items": 2}, _today=date(2026, 12, 26))
            e2 = apisources.jodi_oil({"max_items": 2}, _today=date(2026, 12, 26))

        self.assertEqual(len(e1), 2)
        self.assertEqual(e1, e2)
        self.assertEqual(calls[0][2], 16 * 1024 * 1024)
        self.assertEqual(calls[1][1].get("If-Modified-Since"), "Mon, 21 Dec 2026 09:49:49 GMT")
        self.assertEqual(calls[1][1].get("If-None-Match"), '"abc123"')

        sup, trd = e1
        self.assertEqual(sup["guid"], "jodi-oil:supply:2026-10")
        self.assertEqual(trd["guid"], "jodi-oil:trade:2026-10")
        self.assertNotEqual(sup["link"], trd["link"])
        self.assertEqual(sup["published"], "2026-12-21T09:49:49Z")
        # Matched panel for INDPROD must be US+SA only: 22,000 -> 22,200 (+200 kbd, +0.9%), n=2
        self.assertIn("matched panel n=2", sup["summary"])
        self.assertIn("22,200 kbd in 2026-10 vs 22,000 kbd in 2026-09 (+200 kbd, +0.9%)", sup["summary"])
        self.assertNotIn("RU", sup["summary"])
        self.assertNotIn("IQ", sup["summary"])

        # Verify record_health stays ok with entries_last=2 on 304 cached return
        con = db.connect()
        fetch.record_health(con, [({"name": "JODI", "feed_url": apisources.JODI_PAGE_URL}, e2, None)])
        rep = {r["source"]: r for r in health.report(con)}
        con.close()
        self.assertEqual(rep["JODI"]["status"], "ok")
        self.assertEqual(rep["JODI"]["items_in_feed"], 2)
        self.assertEqual(rep["JODI"]["newest_item"], "2026-12-21T09:49:49Z")

    def test_jan1_rollover_404_and_single_month_merge(self):
        # Case A: Jan 1, 2027 — 2027 CSVs return 404, fall back to primaryyear2026.csv
        csv_2026 = _csv_rows([
            ("US", "2026-11", "CRUDEOIL", "INDPROD", "KBD", 13000, 1),
            ("US", "2026-12", "CRUDEOIL", "INDPROD", "KBD", 13100, 1),
        ])

        def fake_404(url, **kw):
            if "2027" in url:
                return _FakeResp(404, b"", {}, url=url)
            if "primaryyear2026.csv" in url:
                return _FakeResp(200, csv_2026, {"Last-Modified": "Mon, 21 Dec 2026 09:49:49 GMT"}, url=url)
            return _FakeResp(404, b"", {}, url=url)

        with mock.patch.object(apisources.netsafe, "get", side_effect=fake_404):
            e_a = apisources.jodi_oil({"max_items": 2}, _today=date(2027, 1, 1))
        self.assertEqual(e_a[0]["guid"], "jodi-oil:supply:2026-12")

        # Case B: Jan 2027 CSV arrives with only 2027-01 -> merges Dec 2026 from 2026 CSV
        cache = Path(TMP) / apisources.JODI_CACHE_FILE
        cache.unlink(missing_ok=True)
        csv_2027_jan = _csv_rows([
            ("US", "2027-01", "CRUDEOIL", "INDPROD", "KBD", 13300, 1),
        ])

        def fake_merge(url, **kw):
            if "primaryyear2027.csv" in url:
                return _FakeResp(200, csv_2027_jan, {"Last-Modified": "Mon, 22 Feb 2027 10:00:00 GMT"}, url=url)
            if "primaryyear2026.csv" in url:
                return _FakeResp(200, csv_2026, {"Last-Modified": "Mon, 22 Feb 2027 09:50:00 GMT"}, url=url)
            return _FakeResp(404, b"", {}, url=url)

        with mock.patch.object(apisources.netsafe, "get", side_effect=fake_merge):
            e_b = apisources.jodi_oil({"max_items": 2}, _today=date(2027, 2, 22))
        self.assertEqual(e_b[0]["guid"], "jodi-oil:supply:2027-01")
        self.assertIn("13,300 kbd in 2027-01 vs 13,100 kbd in 2026-12 (+200 kbd, +1.5%)", e_b[0]["summary"])
        self.assertEqual(e_b[0]["published"], "2027-02-22T10:00:00Z")

    def test_malformed_csv_raises(self):
        with mock.patch.object(apisources.netsafe, "get", return_value=_FakeResp(200, "col1,col2\n1,2")):
            with self.assertRaises(apisources.ApiError):
                apisources.jodi_oil({"max_items": 2}, _today=date(2026, 12, 26))

    def test_error_scrubs_secrets(self):
        with mock.patch.dict(os.environ, {"FRED_API_KEY": "SUPERSECRETKEY123"}):
            with mock.patch.object(
                apisources.netsafe, "post", side_effect=RuntimeError("boom SUPERSECRETKEY123")
            ):
                with self.assertRaises(apisources.ApiError) as ctx:
                    apisources.worldbank_data360({"max_items": 2})
        self.assertNotIn("SUPERSECRETKEY123", str(ctx.exception))


if __name__ == "__main__":
    try:
        res = unittest.main(exit=False, verbosity=2)
        sys.exit(0 if res.result.wasSuccessful() else 1)
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
