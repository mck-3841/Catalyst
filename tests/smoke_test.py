"""Smoke tests for Catalyst. No network, no API key, no secrets needed.  Run:  python tests/smoke_test.py
GitHub Actions runs this before every deploy; a failure stops the deploy."""
import os
import shutil
import sys
import tempfile
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
DATA = Path(tempfile.mkdtemp(prefix="catalyst-test-"))
for k in ("FLY_APP_NAME", "CATALYST_REQUIRE_LOGIN", "ADMIN_PASSWORD", "GUEST_PASSWORD", "API_KEY", "ARCHIVE_REPO",
          "BACKUP_REPO", "SESSION_SECRET"):
    os.environ.pop(k, None)
os.environ.update({"CATALYST_DATA_DIR": str(DATA), "TZ": "America/New_York"})
sys.path.insert(0, str(APP))
os.chdir(APP)
shutil.copy(APP / "settings.yaml", DATA / "settings.yaml")
shutil.copy(APP / "sources.yaml", DATA / "sources.yaml")

ADMIN_PW, GUEST_PW = "correct horse battery staple x", "guest-password-123"
fails = []


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (f"  ({str(extra)[:300]})" if extra and not cond else ""))
    if not cond:
        fails.append(name)


# ---------------------------------------------------------------- data pipeline (demo AI, seeded articles)
import db  # noqa: E402
import scan  # noqa: E402
from llm import LLM  # noqa: E402

con = db.connect()
now = db.now_iso()
seed = [("Reuters", "news", "Fed holds rates steady as inflation cools", "Federal Reserve kept rates; banks and "
         "treasury yields moved. Oil prices fell as OPEC raised output."),
        ("Brookings Institution", "research", "Tariffs and the semiconductor supply chain", "A study of chip tariffs "
         "on Nvidia, TSMC and data center spending."),
        ("SEC", "news", "<script>alert(1)</script> SEC fines broker", "The SEC fined a broker-dealer.")]
ids = []
for i, (src, typ, title, body) in enumerate(seed):
    cur = con.execute("INSERT INTO items (guid, source, category, type, title, link, published, fetched_at, "
                      "feed_summary, content, content_source) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                      (f"test-{i}", src, "Test", typ, title, f"https://example.com/{i}", now, now, body, body,
                       "feed summary"))
    ids.append(cur.lastrowid)
con.commit()
errors = []
analysed, _ = scan.analyse_items(con, ids, LLM(demo=True), errors)
check("pipeline: demo analysis of seeded items", analysed == len(ids), f"{analysed} {errors}")
con.close()

# ---------------------------------------------------------------- dashboard + sign-in (Streamlit AppTest)
from streamlit.testing.v1 import AppTest  # noqa: E402
import browser  # noqa: E402

browser.get_cookie = lambda name: None                      # AppTest has no real browser
browser.client_info = lambda: ("203.0.113.0/24", "Mozilla/5.0 (Macintosh) Chrome/124 test")


def page_text(at):
    out = []
    for kind in ("markdown", "caption", "error", "info", "warning", "success"):
        try:
            out += [str(e.value) for e in getattr(at, kind)]
        except Exception:
            pass
    return "\n".join(out)


def tabs(at):
    try:
        return [t.label for t in at.tabs]
    except Exception:
        return []


def run(env):
    for k in ("CATALYST_REQUIRE_LOGIN", "ADMIN_PASSWORD", "GUEST_PASSWORD"):
        os.environ.pop(k, None)
    os.environ.update(env)
    at = AppTest.from_file(str(APP / "app.py"), default_timeout=120)
    at.run()
    return at


def login(at, pw):
    at.text_input[0].input(pw)
    [b for b in at.button if "Sign in" in str(b.label)][0].click()
    at.run()


at = run({})
check("local: dashboard loads without error", not at.exception, at.exception)
check("local: Admin tab present", "Admin" in tabs(at), tabs(at))
check("local: article cards rendered", 'class="card' in page_text(at))
check("local: headline HTML is escaped", "<script>alert(1)</script>" not in page_text(at))

srv = {"CATALYST_REQUIRE_LOGIN": "1", "ADMIN_PASSWORD": ADMIN_PW, "GUEST_PASSWORD": GUEST_PW}
at = run(srv)
check("server: login screen, no dashboard", "Sign in to continue" in page_text(at) and not tabs(at))
login(at, "wrong-password")
check("server: wrong password rejected", not tabs(at) and "didn't work" in page_text(at), page_text(at)[-300:])

at = run(srv)
login(at, GUEST_PW)
check("guest: dashboard shown", bool(tabs(at)), page_text(at)[-300:])
check("guest: no Admin tab", "Admin" not in tabs(at), tabs(at))
check("guest: no scan button", not any("scan" in str(b.label).lower() for b in at.button))

at = run(srv)
login(at, ADMIN_PW)
check("admin: must set up 2FA before seeing the dashboard",
      "Admin" not in tabs(at) and "two-step" in page_text(at).lower(), page_text(at)[-300:])

at = run({"CATALYST_REQUIRE_LOGIN": "1", "ADMIN_PASSWORD": "too-short"})
login(at, "too-short")
check("server: admin password under 16 characters never accepted", not tabs(at))

# ---------------------------------------------------------------- security helpers
import netsafe  # noqa: E402
import ui  # noqa: E402

for bad in ("http://127.0.0.1/", "http://169.254.169.254/latest/meta-data", "file:///etc/passwd", "http://[::1]/",
            "http://10.0.0.1/", "gopher://example.com/", "http://0.0.0.0/", "http://[::ffff:127.0.0.1]/"):
    check(f"netsafe refuses {bad}", not netsafe.is_public_http_url(bad))
card = ui.news_card({"title": "<script>x</script>", "link": "javascript:alert(1)", "source": "<b>s</b>",
                     "summary": "<img src=x onerror=alert(1)>", "published": now, "impact_score": 3}, [], [],
                    lambda t: t)
check("ui: card text escaped", "<script>" not in card and "<img src=x" not in card)
check("ui: javascript: link neutralised", "javascript:" not in card)

# ---------------------------------------------------------------- backup + restore round trip
import manage  # noqa: E402

check("manage: backup (local only)", manage.main(["backup", "--no-push"]) == 0)
snaps = manage._snapshots(DATA / "backups")
check("manage: snapshot listed", bool(snaps), snaps)
try:
    manage.main(["restore", "--local", "--snapshot", "../../../etc"])
    traversal_blocked = False
except SystemExit:
    traversal_blocked = True
check("manage: restore refuses paths outside the backups folder", traversal_blocked)
if snaps:
    check("manage: restore from local snapshot", manage.main(["restore", "--local", "--snapshot", snaps[0]]) == 0)
    con = db.connect()
    check("manage: restored database has the articles", con.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 3)
    con.close()

# ---------------------------------------------------------------- fixes from the code review
import ipaddress  # noqa: E402
import json  # noqa: E402
import subprocess  # noqa: E402
import time as _time  # noqa: E402
import alerts  # noqa: E402
import apisources  # noqa: E402
import auth_store as A  # noqa: E402
import health  # noqa: E402
import llm  # noqa: E402
import predict  # noqa: E402
from guest_pages import PREFS_COOKIE as GP_COOKIE  # noqa: E402
import sources_file  # noqa: E402
from datetime import date  # noqa: E402

for addr in ("64:ff9b::7f00:1", "64:ff9b::a00:1", "::ffff:169.254.169.254", "2002:a00:1::", "fdaa::3", "100.64.0.1"):
    check(f"netsafe refuses address {addr}", not netsafe._ip_ok(ipaddress.ip_address(addr)))
for addr in ("8.8.8.8", "2606:4700::1111"):
    check(f"netsafe allows public address {addr}", netsafe._ip_ok(ipaddress.ip_address(addr)))


class _Drip:                                   # a response that sends a little data forever
    def iter_content(self, n):
        while True:
            _time.sleep(0.05)
            yield b"x"


t0 = _time.monotonic()
try:
    netsafe._read(_Drip(), 10**9, _time.monotonic() + 0.5)
    stopped = False
except netsafe.TooSlow:
    stopped = True
check("netsafe stops a slow-drip download at its deadline", stopped and _time.monotonic() - t0 < 2)
try:
    netsafe._check("https://example.com/x", {"api.bls.gov"})
    host_ok = False
except netsafe.UnsafeURL:
    host_ok = True
check("data-source host list enforced on every hop", host_ok)

ch = llm.clean_change({"changed": "false", "headline": ["a", "b"], "what_changed": {"x": 1}, "impact_changed": "yes"})
check("AI 'changed': \"false\" is treated as not changed", ch["changed"] is False and ch["impact_changed"] is True)
check("AI list/dict text fields become plain text", isinstance(ch["headline"], str) and isinstance(ch["what_changed"], str))
check("AI impact score Infinity handled",
      llm.clean_analysis(json.loads('{"summary": "x", "impact_score": Infinity}'))["impact_score"] == 1)
check("leap day year-ago date", apisources._year_before(date(2028, 2, 29)) == date(2027, 2, 28))
check("prediction day uses daylight time",          # 20:30 UTC in July = 4:30 PM EDT, after the close
      predict._local_day("2026-07-01T20:30:00Z") == "2026-07-02" and predict._local_day("2026-07-01T19:30:00Z") == "2026-07-01")
try:
    sources_file.add_source("Evil\n  - name: x", "News", "news", "https://example.com/feed", check_dns=False)
    ctrl_ok = False
except sources_file.SourceError:
    ctrl_ok = True
check("sources.yaml refuses names with line breaks", ctrl_ok)

# scan lock: a second scan exits with ALREADY_RUNNING while the lock is held
import fcntl  # noqa: E402
lock = DATA / "scan.lock"
with open(lock, "a+") as lf:
    fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
    rc = subprocess.run([sys.executable, str(APP / "scan.py"), "--demo", "--max", "1"], cwd=APP,
                        capture_output=True, text=True, env=dict(os.environ)).returncode
check("a second scan is refused while one runs", rc == scan.ALREADY_RUNNING, rc)

# failed analyses are not retried forever
con = db.connect()
cur = con.execute("INSERT INTO items (guid, source, category, type, title, link, published, fetched_at, content) "
                  "VALUES ('retry-1','T','Test','news','Retry me','https://example.com/r',?,?,'x')", (now, now))
rid = cur.lastrowid
con.execute("UPDATE items SET analysis_attempts=? WHERE id=?", (scan.MAX_ATTEMPTS, rid))
con.commit()
check("items that failed analysis 3 times are not retried", rid not in scan.pending_backlog(con, [], 100))
con.close()

# alerts: a failed send does not block the next try
os.environ.update({"RESEND_API_KEY": "re_test", "ALERT_EMAIL": "me@example.com"})
_orig = alerts._send_resend
alerts._send_resend = lambda subject, text: (_ for _ in ()).throw(RuntimeError("network down"))
alerts.send("test", "first try")
alerts._send_resend = lambda subject, text: "sent (test)"
ok_send, _msg = alerts.send("test", "second try")
alerts._send_resend = _orig
for k in ("RESEND_API_KEY", "ALERT_EMAIL"):
    os.environ.pop(k, None)
check("a failed alert can be retried right away", ok_send)

check("disk space check works", health.disk() is not None and "GB free" in health.disk_text(health.disk()))

# sign-in hardening
os.environ.update({"CATALYST_REQUIRE_LOGIN": "1", "GUEST_PASSWORD": "short"})
check("short guest password ignored on a server", A.guest_password() == "")
os.environ.pop("GUEST_PASSWORD")
for _ in range(A.TOTP_MAX_FAILS):
    A.record_totp_failure()
check("2FA code entry locks after 20 wrong codes", A.totp_locked())
A.clear_totp_failures()
check("clear-lockouts unlocks it", not A.totp_locked())
dev = A.device_id("ua-test", "203.0.113.0/24")
A.note_admin_device(dev)
check("known admin device recognised", A.known_admin_device(dev) and not A.known_admin_device("nope"))
os.environ.pop("CATALYST_REQUIRE_LOGIN")

# personal sign-in codes for invites
import re as _re  # noqa: E402
inv, link_code, login_code = A.create_invite("Sam Smith", None, "test")
check("invite: personal code looks like SAM-XXXX-XXXX",
      bool(_re.fullmatch(r"SAM-[0-9A-HJKMNP-TV-Z]{4}-[0-9A-HJKMNP-TV-Z]{4}", login_code)), login_code)
check("invite: only a keyed hash of the code is stored",
      login_code not in json.dumps(A.list_invites()) and A.get_invite(inv["id"]).get("login_hash"))
sloppy = " " + login_code.lower().replace("-", " ").replace("0", "o").replace("1", "l") + " "
check("invite: code accepted typed sloppily (lower case, spaces, O for 0, l for 1)",
      A.find_invite(sloppy)[0] and A.find_invite(sloppy)[0]["id"] == inv["id"], sloppy)
check("invite: link code still works", A.find_invite(link_code)[0]["id"] == inv["id"])
check("invite: a wrong code is refused", A.find_invite("SAM-AAAA-AAAA")[0] is None)
newer = A.new_login_code(inv["id"])
check("invite: a new code replaces the old one", A.find_invite(newer)[0] and A.find_invite(login_code)[0] is None)
A.revoke_invite(inv["id"])
check("invite: revoking stops the code", A.find_invite(newer)[0] is None)
inv2, _, code2 = A.create_invite("Olivia", None, "")
check("invite: names with O/I/L still work", A.find_invite(code2.lower())[0]["id"] == inv2["id"], code2)

srv2 = {"CATALYST_REQUIRE_LOGIN": "1", "ADMIN_PASSWORD": ADMIN_PW}
at = run(srv2)
login(at, code2.lower())
check("sign-in page: a guest signs in with their personal code", "Admin" not in tabs(at) and bool(tabs(at)),
      page_text(at)[-300:])
acts = [json.loads(line) for line in open(DATA / "auth" / "activity.jsonl")]
check("sign-in log says it was the personal code",
      any(e.get("label") == "Olivia" and "personal sign-in code" in (e.get("reason") or "") for e in acts))
os.environ.pop("CATALYST_REQUIRE_LOGIN", None)
os.environ.pop("ADMIN_PASSWORD", None)

# the admin Access page shows invites, including an old one made before codes existed
_d2 = A._read(A.INVITES, {"invites": []})
_d2["invites"].append({"id": "legacy1", "label": "Old invite", "note": "", "hash": A.sha("x"), "created": A.now(),
                       "expires": None, "revoked": None, "uses": 0, "last_used": None})
A._write(A.INVITES, _d2)
at = run({"ADMIN_PASSWORD": ADMIN_PW})              # sign-in on (needed for the Access page), not a server
login(at, ADMIN_PW)
at.session_state["nav_tab"] = "Admin"
at.session_state["admin_page"] = "Access"
at.run()
_btns = [str(b.label) for b in at.button]
check("Access page: invites listed with New code / Make code buttons",
      not at.exception and "Make code" in _btns and "New code" in _btns, (at.exception, _btns))
_mk = [b for b in at.button if str(b.label) == "Make code"]
if _mk:
    _mk[0].click()
    at.run()
check("Access page: Make code shows the code and a message to send",
      bool(_mk) and not at.exception and any("OLD-" in str(c.value) for c in at.code)
      and any("sign-in code" in str(c.value) for c in at.code), [str(c.value)[:60] for c in at.code])
os.environ.pop("ADMIN_PASSWORD", None)

# lazy tabs: on the About tab no article cards are built
at = run({})
at.session_state["nav_tab"] = "About"
at.run()
check("only the open tab is computed", not at.exception and 'class="card' not in page_text(at)
      and "About Catalyst" in page_text(at), at.exception)

# ---------------------------------------------------------------- event study (Prediction check, Stock reactions)
import econcal  # noqa: E402

con = db.connect()
predict.ensure_tables(con)
days = ["2026-11-02", "2026-11-03", "2026-11-04", "2026-11-05", "2026-11-06", "2026-11-09", "2026-11-10",
        "2026-11-11", "2026-11-12", "2026-11-13"]
spy = [400, 404, 400, 408, 400, 420, 420, 420, 420, 420]
aaa = [100, 110, 99, 121, 100, 132, 132, 132, 132, 132]
bbb = [50, 50, 49, 48, 47, 46, 46, 46, 46, 46]
con.executemany("INSERT OR REPLACE INTO prices (ticker, day, close) VALUES (?,?,?)",
                [("SPY", d, c) for d, c in zip(days, spy)] + [("AAA", d, c) for d, c in zip(days, aaa)]
                + [("BBB", d, c) for d, c in zip(days, bbb)])


def _event(guid, title, published, tickers, direction, score, source="Wire"):
    c = con.execute("INSERT INTO items (guid, source, category, type, title, link, published, fetched_at, content) "
                    "VALUES (?,?,?,?,?,?,?,?,?)", (guid, source, "Test", "news", title, f"https://example.com/{guid}",
                                                   published, published, "x"))
    con.execute("INSERT INTO analyses (item_id, summary, impact_score, market_direction, tickers, demo, created_at) "
                "VALUES (?,?,?,?,?,0,?)", (c.lastrowid, "s", score, direction, json.dumps(tickers), published))
    return c.lastrowid


# 15:00 UTC Nov 3 = 10 AM Eastern: event day Nov 3, base close Nov 2
_event("ev1", "AAA wins contract", "2026-11-03T15:00:00Z", ["AAA", "^GSPC", "SPY"], "positive", 4)
_event("ev1b", "AAA repeat, same day", "2026-11-03T16:00:00Z", ["AAA"], "negative", 2)       # same symbol + day: ignored
# 22:00 UTC Nov 2 = 5 PM Eastern, after the close: counts from Nov 3 too, but for BBB
_event("ev2", "BBB warns", "2026-11-02T22:00:00Z", ["BBB"], "negative", 2)
_event("ev3", "AAA follow-up", "2026-11-05T14:00:00Z", ["AAA"], "positive", 4)
con.commit()
es = predict.event_study(con)
by = {(r["symbol"], r["event_day"]): r for r in es["rows"]}
check("event study: one row per symbol per day, indexes and SPY left out",
      sorted(by) == [("AAA", "2026-11-03"), ("AAA", "2026-11-05"), ("BBB", "2026-11-03")], sorted(by))
r1 = by[("AAA", "2026-11-03")]
check("event study: abnormal returns match a hand calculation (9%, 19%, 27%)",
      abs(r1["ar1"] - 0.09) < 1e-9 and abs(r1["ar3"] - 0.19) < 1e-9 and abs(r1["ar5"] - 0.27) < 1e-9 and r1["hit"] is True,
      r1)
r2 = by[("BBB", "2026-11-03")]                          # base Nov 2: 50 -> Nov 9 46 = -8%, SPY +5% -> -13%
check("event study: after-close article counts from the next day; negative call right",
      abs(r2["ar5"] - (-0.08 - 0.05)) < 1e-9 and r2["hit"] is True, r2)
check("event study: summary and calibration tables",
      es["summary"]["measured"] == 3 and es["summary"]["calls"] == 3 and es["summary"]["hits"] >= 2
      and [b["events"] for b in es["by_score"]] == [0, 1, 0, 2, 0] and es["by_source"][0]["source"] == "Wire"
      and es["by_source"][0]["events"] == 3, es["summary"])


def _fake_fetch(sym, rng, timeout=15):
    if sym == "ZZZZ":
        raise KeyError("no chart data")
    return [(d, 10.0 + i) for i, d in enumerate(days)]


_event("ev4", "New stock", "2026-11-04T15:00:00Z", ["CCC", "ZZZZ"], "positive", 3)
con.commit()
need = predict.symbols_needing_prices(con)
check("event study: symbols without prices are queued for download", "CCC" in need and "ZZZZ" in need, need)
note = predict.refresh_event_prices(con, fetcher=_fake_fetch, pause=0)
need = predict.symbols_needing_prices(con)
check("event study: downloaded and unknown symbols leave the queue", "CCC" not in need and "ZZZZ" not in need,
      (note, need))
con.close()

# ---------------------------------------------------------------- economic calendar (Today page)
_today = econcal._today()
_d = lambda n: (_today + __import__("datetime").timedelta(days=n)).isoformat()  # noqa: E731
os.environ["FRED_API_KEY"] = "testfredkey123"
fred_rows = econcal.fred_events(today=_today, get_json=lambda url, **k: {"release_dates": [
    {"release_id": 10, "release_name": "Consumer Price Index", "date": _d(3)},
    {"release_id": 50, "release_name": "Employment Situation", "date": _d(5)},
    {"release_id": 101, "release_name": "FOMC Press Release", "date": _d(9)},
    {"release_id": 18, "release_name": "H.15 Selected Interest Rates", "date": _d(1)},
    {"release_id": 10, "release_name": "Consumer Price Index", "date": _d(40)},
    {"release_id": 54, "release_name": "Personal Income and Outlays", "date": _d(-2)}]})
check("calendar: FRED releases filtered to the ones that matter, two weeks ahead",
      [r["title"] for r in fred_rows] == ["CPI inflation report", "Jobs report (payrolls, unemployment)",
                                          "Fed rate decision (FOMC)", "PCE inflation, income and spending"]
      and fred_rows[2]["kind"] == "fed", [r["title"] for r in fred_rows])
os.environ.pop("FRED_API_KEY")
try:
    econcal.fred_events(today=_today, get_json=lambda url, **k: {})
    skipped = False
except apisources.SourceSkipped:
    skipped = True
check("calendar: FRED part skipped quietly without a key", skipped)
auc = econcal.auction_events(today=_today, get_json=lambda url, **k: {"data": [
    {"security_type": "Bill", "security_term": "13-Week", "auction_date": _d(2), "cusip": "B1"},
    {"security_type": "Note", "security_term": "10-Year", "auction_date": _d(4), "cusip": "N1",
     "offering_amt": "39000000000", "reopening": "Yes"}]})
check("calendar: Treasury coupon auctions only, with size",
      len(auc) == 1 and auc[0]["title"] == "Treasury 10-Year Note auction" and auc[0]["detail"] == "$39 billion (reopening)",
      auc)
os.environ["FINNHUB_API_KEY"] = "testfinnhub123"
ern = econcal.earnings_events(today=_today, symbols={"NVDA"}, get_json=lambda url, **k: {"earningsCalendar": [
    {"symbol": "NVDA", "date": _d(6), "hour": "amc", "quarter": 4, "year": 2026, "epsEstimate": 1.234},
    {"symbol": "TINY", "date": _d(6), "hour": "bmo"}]})
os.environ.pop("FINNHUB_API_KEY")
check("calendar: earnings for known companies only",
      len(ern) == 1 and ern[0]["detail"] == "Q4 2026, after the close, EPS estimate 1.23", ern)

con = db.connect()
_bad = lambda today: (_ for _ in ()).throw(RuntimeError("down"))  # noqa: E731
econcal.refresh(con, log=lambda m: None, sources=(("fred", lambda today: fred_rows), ("treasury", lambda today: auc),
                                                   ("finnhub", lambda today: ern)))
econcal.refresh(con, log=lambda m: None, sources=(("fred", _bad), ("treasury", lambda today: auc)))
up = econcal.upcoming(con, tax_rows=[{"title": "IRS final rule <b>", "link": "https://www.federalregister.gov/d/1",
                                      "effective_on": _d(7), "comments_close_on": None}])
check("calendar: a failing source keeps its last events; tax dates included; sorted by day",
      [e["title"] for e in up] == ["CPI inflation report", "Treasury 10-Year Note auction",
                                   "Jobs report (payrolls, unemployment)", "NVDA earnings", "Tax rule takes effect",
                                   "Fed rate decision (FOMC)"], [e["title"] for e in up])
# just released: the PCE event 2 days ago, an item that only contains "SpaceX" must not match, the real one must
con.execute("INSERT INTO items (guid, source, category, type, title, link, published, fetched_at) VALUES "
            "('sx','Wire','Test','news','SpaceX raises money','https://example.com/sx',?,?)",
            (_d(-2) + "T14:00:00Z", _d(-2) + "T14:00:00Z"))
con.commit()
rel = econcal.just_released(con)
check("calendar: 'PCE' does not match 'SpaceX'", len(rel) == 1 and rel[0]["item"] is None, rel)
c = con.execute("INSERT INTO items (guid, source, category, type, title, link, published, fetched_at) VALUES "
                "('pce','BEA','Test','news','PCE inflation rose 0.2% in November','https://example.com/pce',?,?)",
                (_d(-2) + "T15:00:00Z", _d(-2) + "T15:00:00Z"))
con.execute("INSERT INTO analyses (item_id, summary, impact_score, demo) VALUES (?, 'PCE up', 4, 0)", (c.lastrowid,))
con.commit()
rel = econcal.just_released(con)
check("calendar: released data lined up with the Catalyst item and its score",
      rel[0]["item"] and rel[0]["item"]["title"].startswith("PCE") and rel[0]["item"]["impact_score"] == 4, rel)
html_cal = ui.calendar_html(up, rel, _today)
check("calendar: HTML escaped", "<b>" not in html_cal.replace("<b>PCE", "").replace("<b>CPI", "")
      and "&lt;b&gt;" in html_cal)
con.close()

import streamlit as st  # noqa: E402
st.cache_data.clear()
at = run({})
check("Today tab is the first tab for the admin too", tabs(at)[:1] == ["Today"], tabs(at))
check("Today shows the economic calendar", not at.exception and "CPI inflation report" in page_text(at)
      and "Treasury 10-Year Note auction" in page_text(at), at.exception)
at.session_state["nav_tab"] = "Prediction check"
at.run()
labels = [m.label for m in at.metric]
check("Prediction check shows stock reactions", not at.exception and "Events measured" in labels
      and "Direction right, 5 days" in labels, (at.exception, labels))

# Stories tab: a guest sees developing stories; a saved filter that hides them says so and can be cleared
import streamlit as st  # noqa: E402
con = db.connect()
_sid = con.execute("INSERT INTO stories (label, created_at, updated_at) VALUES ('t',?,?)", (now, now)).lastrowid
for _i, _t in enumerate(["SEC appoints board member", "SEC approves board budget"]):
    con.execute("INSERT INTO items (guid, source, category, type, title, link, published, fetched_at, feed_summary,"
                " content, content_source, story_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (f"story-{_i}", "SEC", "Test", "news", _t, f"https://example.com/s{_i}", now, now, _t, _t,
                 "feed summary", _sid))
con.commit()
con.close()
st.cache_data.clear()
at = run(srv)
login(at, GUEST_PW)
at.session_state["nav_tab"] = "Stories"
at.run()
check("Stories: a guest sees developing stories", not at.exception and "2 items</span>" in page_text(at),
      (at.exception, page_text(at)[-300:]))
browser.get_cookie = lambda name: '{"f_mytick": "NVDA"}' if name == GP_COOKIE else None
at = run(srv)
login(at, GUEST_PW)
browser.get_cookie = lambda name: None
at.session_state["nav_tab"] = "Stories"
at.run()
check("Stories: filters that hide every story are named on the page",
      "Filters on:" in page_text(at) and "My tickers: NVDA" in page_text(at)
      and "hidden by your filters" in page_text(at), page_text(at)[-300:])
[b for b in at.button if b.label == "Clear filters"][0].click()
at.run()
check("Stories: Clear filters brings the stories back", not at.exception and "Filters on:" not in page_text(at)
      and "2 items</span>" in page_text(at), (at.exception, page_text(at)[-300:]))

# an empty dashboard (nothing in the loaded window) with a saved "My tickers" filter must not crash
con = db.connect()
con.execute("UPDATE items SET published='2020-01-01T00:00:00Z', fetched_at='2020-01-01T00:00:00Z'")
con.commit()
con.close()
import streamlit as st  # noqa: E402
st.cache_data.clear()                          # make the dashboard reload from the database
browser.get_cookie = lambda name: '{"f_mytick": "NVDA"}' if name == GP_COOKIE else None
at = run({})
browser.get_cookie = lambda name: None
check("empty dashboard with a ticker filter loads", not at.exception, at.exception)

shutil.rmtree(DATA, ignore_errors=True)
print(f"\n{len(fails)} failure(s)" + (": " + ", ".join(fails) if fails else ""))
sys.exit(1 if fails else 0)
