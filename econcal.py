"""Economic calendar for the Today page: what is coming up in the next two weeks, and what just came out.

Sources (all read by the scan, never by a page load; stored in the calendar_events table):
  * FRED release calendar (FRED_API_KEY): CPI, the jobs report, PPI, GDP, PCE, retail sales, JOLTS, industrial
    production, housing starts, consumer sentiment and the Fed's rate decisions (FOMC press release).
  * U.S. Treasury Fiscal Data: announced Note, Bond, TIPS and FRN auctions (no key).
  * Finnhub earnings calendar (optional FINNHUB_API_KEY, free plan): earnings dates for the companies the app
    knows and your watchlist. Without the key this part is skipped quietly.
  * Tax deadlines: effective dates and comment deadlines already saved for the Tax tab (no download).

"Just released" lines up a past calendar event with the Catalyst item that reported it (for example the BLS CPI
item), with the AI's impact score, so you can see what the numbers were and how the app rated them.
"""
import re
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import apisources

ET = ZoneInfo("America/New_York")
AHEAD_DAYS = 14
KEEP_PAST_DAYS = 60
FRED_DATES = "https://api.stlouisfed.org/fred/releases/dates"
FINNHUB_EARNINGS = "https://finnhub.io/api/v1/calendar/earnings"

# FRED release name (matched case-insensitively, as a prefix or whole word run) -> how it is shown, and the
# words that find the Catalyst item reporting it once it is out.
RELEASES = [
    ("Consumer Price Index", "CPI inflation report", "data", ("CPI",)),
    ("Employment Situation", "Jobs report (payrolls, unemployment)", "data", ("Nonfarm payrolls", "Unemployment rate")),
    ("Producer Price Index", "PPI producer prices", "data", ("PPI",)),
    ("Gross Domestic Product", "GDP", "data", ("GDP", "Gross Domestic Product")),
    ("Personal Income and Outlays", "PCE inflation, income and spending", "data", ("PCE", "Personal Income")),
    ("Advance Monthly Sales for Retail and Food Services", "Retail sales", "data", ("Retail sales", "retail sales")),
    ("Job Openings and Labor Turnover Survey", "JOLTS job openings", "data", ("JOLTS", "job openings")),
    ("G.17 Industrial Production and Capacity Utilization", "Industrial production", "data", ("Industrial production",)),
    ("New Residential Construction", "Housing starts", "data", ("Housing starts", "housing starts")),
    ("Surveys of Consumers", "Consumer sentiment (U. Michigan)", "data", ("consumer sentiment", "Consumer Sentiment")),
    ("FOMC Press Release", "Fed rate decision (FOMC)", "fed", ("FOMC", "Federal Open Market Committee")),
]
KIND_LABELS = {"data": "Economic data", "fed": "Federal Reserve", "auction": "Treasury auction", "earnings": "Earnings",
               "tax": "Tax"}


def ensure_table(con):
    con.execute("""CREATE TABLE IF NOT EXISTS calendar_events (
        id TEXT PRIMARY KEY, day TEXT, kind TEXT, title TEXT, detail TEXT, source TEXT, link TEXT,
        symbol TEXT, match TEXT, fetched_at TEXT)""")
    con.execute("CREATE INDEX IF NOT EXISTS calendar_day ON calendar_events(day)")


def _today():
    return datetime.now(ET).date()


def _release_for(name):
    n = (name or "").strip().lower()
    for fred_name, label, kind, match in RELEASES:
        if n == fred_name.lower() or n.startswith(fred_name.lower()):
            return label, kind, match
    return None


# ---------------------------------------------------------------- sources
def fred_events(today=None, get_json=None):
    """Upcoming release dates from FRED's calendar (FRED_API_KEY). Raises SourceSkipped without the key."""
    from urllib.parse import urlencode
    key = apisources._env("FRED_API_KEY")
    if not key:
        raise apisources.SourceSkipped("FRED_API_KEY is not set")
    get_json = get_json or apisources._get_json
    today = today or _today()
    start, end = today - timedelta(days=7), today + timedelta(days=AHEAD_DAYS)
    url = FRED_DATES + "?" + urlencode({
        "api_key": key, "file_type": "json", "include_release_dates_with_no_data": "true",
        "realtime_start": start.isoformat(), "realtime_end": end.isoformat(),
        "sort_order": "asc", "order_by": "release_date", "limit": 1000})
    data = get_json(url)
    out = []
    for r in (data.get("release_dates") if isinstance(data, dict) else None) or []:
        d = str(r.get("date") or "")[:10]
        hit = _release_for(r.get("release_name"))
        if not hit or not (start.isoformat() <= d <= end.isoformat()):
            continue
        label, kind, match = hit
        out.append({"id": f"fred:{r.get('release_id')}:{d}", "day": d, "kind": kind, "title": label,
                    "detail": str(r.get("release_name") or "")[:200], "source": "fred",
                    "link": f"https://fred.stlouisfed.org/releases/calendar?rid={int(r.get('release_id') or 0)}",
                    "symbol": None, "match": "|".join(match)})
    return out


def auction_events(today=None, get_json=None):
    """Announced Treasury coupon auctions (Notes, Bonds, TIPS, FRNs) from today on."""
    get_json = get_json or apisources._get_json
    today = today or _today()
    from urllib.parse import urlencode
    url = (apisources.TREAS + "v1/accounting/od/auctions_query?" + urlencode(
        {"sort": "auction_date", "page[size]": 100, "filter": f"auction_date:gte:{today.isoformat()}"}, safe=":,()"))
    data = get_json(url)
    out = []
    for r in (data.get("data") if isinstance(data, dict) else None) or []:
        stype = str(r.get("security_type") or "").strip()
        d = str(r.get("auction_date") or "")[:10]
        if stype not in ("Note", "Bond", "TIPS", "FRN") or not d or d > (today + timedelta(days=AHEAD_DAYS)).isoformat():
            continue
        term = str(r.get("security_term") or "").strip()
        offer = apisources._num(r.get("offering_amt"))
        reopen = str(r.get("reopening") or "").strip().lower() == "yes"
        label = f"{term} {stype}" if stype != "TIPS" else f"{term} TIPS"
        detail = (f"${offer / 1e9:.0f} billion" if offer else "") + (" (reopening)" if reopen else "")
        out.append({"id": f"auction:{r.get('cusip')}:{d}", "day": d, "kind": "auction",
                    "title": f"Treasury {label} auction", "detail": detail.strip(), "source": "treasury",
                    "link": "https://www.treasurydirect.gov/auctions/upcoming/", "symbol": None,
                    "match": "Treasury " + label})
    return out


def earnings_events(today=None, get_json=None, symbols=None):
    """Earnings dates for well-known companies and the watchlist (FINNHUB_API_KEY, optional)."""
    from urllib.parse import urlencode
    key = apisources._env("FINNHUB_API_KEY")
    if not key:
        raise apisources.SourceSkipped("FINNHUB_API_KEY is not set (optional: earnings dates)")
    get_json = get_json or apisources._get_json
    today = today or _today()
    if symbols is None:
        import tickers as T
        symbols = set(T.COMPANIES.values()) | set(apisources._known_tickers())
    url = FINNHUB_EARNINGS + "?" + urlencode({"from": today.isoformat(),
                                              "to": (today + timedelta(days=AHEAD_DAYS)).isoformat(), "token": key})
    data = get_json(url, max_bytes=8 * 1024 * 1024)
    out = []
    when = {"bmo": "before the open", "amc": "after the close", "dmh": "during market hours"}
    for r in (data.get("earningsCalendar") if isinstance(data, dict) else None) or []:
        sym = str(r.get("symbol") or "").strip().upper()
        d = str(r.get("date") or "")[:10]
        if sym not in symbols or not d:
            continue
        est = apisources._num(r.get("epsEstimate"))
        q, y = r.get("quarter"), r.get("year")
        bits = [f"Q{q} {y}" if q and y else "", when.get(str(r.get("hour") or "").lower(), ""),
                f"EPS estimate {est:.2f}" if est is not None else ""]
        out.append({"id": f"earnings:{sym}:{d}", "day": d, "kind": "earnings", "title": f"{sym} earnings",
                    "detail": ", ".join(b for b in bits if b), "source": "finnhub",
                    "link": f"https://finance.yahoo.com/quote/{sym}", "symbol": sym, "match": sym})
    return out


SOURCES = (("fred", fred_events), ("treasury", auction_events), ("finnhub", earnings_events))


def refresh(con, log=print, sources=SOURCES):
    """Download the calendar (called by the scan). A source that fails keeps its last good events.
    Returns a short note."""
    ensure_table(con)
    today = _today()
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    notes = []
    for name, fn in sources:
        try:
            rows = fn(today=today)
        except apisources.SourceSkipped as e:
            notes.append(f"{name} skipped ({e})")
            continue
        except Exception as e:
            notes.append(f"{name} failed ({apisources.redact(str(e))[:120]})")
            continue
        # replace this source's upcoming events (schedules move); past ones are kept for "just released"
        con.execute("DELETE FROM calendar_events WHERE source=? AND day >= ?", (name, today.isoformat()))
        con.executemany("""INSERT OR REPLACE INTO calendar_events
                           (id, day, kind, title, detail, source, link, symbol, match, fetched_at)
                           VALUES (?,?,?,?,?,?,?,?,?,?)""",
                        [(r["id"], r["day"], r["kind"], r["title"], r["detail"], r["source"], r["link"],
                          r["symbol"], r["match"], now) for r in rows])
        notes.append(f"{name} {len(rows)}")
    con.execute("DELETE FROM calendar_events WHERE day < ?", ((today - timedelta(days=KEEP_PAST_DAYS)).isoformat(),))
    con.commit()
    note = "calendar: " + ", ".join(notes)
    log(f"  {note}")
    return note


# ---------------------------------------------------------------- reading (page loads: database only)
def upcoming(con, today=None, days=AHEAD_DAYS, tax_rows=None):
    """Events from today through `days` days ahead, soonest first, tax dates included."""
    ensure_table(con)
    today = today or _today()
    end = (today + timedelta(days=days)).isoformat()
    rows = [dict(r) for r in con.execute(
        "SELECT * FROM calendar_events WHERE day >= ? AND day <= ? ORDER BY day, kind, title",
        (today.isoformat(), end))]
    for t in tax_rows or []:
        for field, what in (("effective_on", "takes effect"), ("comments_close_on", "comments due")):
            d = str(t.get(field) or "")[:10]
            if d and today.isoformat() <= d <= end:
                rows.append({"id": f"tax:{t.get('link')}:{field}", "day": d, "kind": "tax",
                             "title": f"Tax rule {what}", "detail": str(t.get("title") or "")[:160],
                             "source": "federal register", "link": t.get("link"), "symbol": None, "match": ""})
    rows.sort(key=lambda r: (r["day"], list(KIND_LABELS).index(r["kind"]) if r["kind"] in KIND_LABELS else 9,
                             r["title"]))
    return rows


def just_released(con, today=None, days=7):
    """Calendar events from the last `days` days, each with the Catalyst item that reported it (if found):
    [{event..., "item": {id, title, link, source, impact_score, summary} or None}]."""
    ensure_table(con)
    today = today or _today()
    since = (today - timedelta(days=days)).isoformat()
    out = []
    for ev in con.execute("SELECT * FROM calendar_events WHERE day >= ? AND day < ? AND kind IN ('data','fed','auction') "
                          "ORDER BY day DESC", (since, today.isoformat())):
        ev = dict(ev)
        out.append(dict(ev, item=_match_item(con, ev)))
    return out


def _match_item(con, ev):
    """The item, published from the event day to two days later, whose title contains one of the event's words."""
    words = [w for w in (ev.get("match") or "").split("|") if w.strip()]
    if not words:
        return None
    d = date.fromisoformat(ev["day"])
    start = f"{d.isoformat()}T00:00:00Z"
    end = f"{(d + timedelta(days=3)).isoformat()}T00:00:00Z"
    cond = " OR ".join(["i.title LIKE ? ESCAPE '\\'"] * len(words))
    params = [start, end] + ["%" + w.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
                             for w in words]
    rows = con.execute(f"""SELECT i.id, i.title, i.link, i.source, a.impact_score, a.summary
                           FROM items i LEFT JOIN analyses a ON a.item_id = i.id
                           WHERE i.published >= ? AND i.published < ? AND ({cond})
                           ORDER BY a.impact_score DESC, i.published LIMIT 50""", params).fetchall()
    # whole words only ("PCE" must not match "SpaceX")
    pats = [re.compile(r"(?<![A-Za-z0-9])" + re.escape(w) + r"(?![A-Za-z0-9])", re.I) for w in words]
    for r in rows:
        if any(p.search(r["title"] or "") for p in pats):
            return dict(r)
    return None
