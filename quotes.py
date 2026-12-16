"""Last-5-trading-days prices for the dashboard's little charts.

* Prices come from Yahoo Finance's free chart service (same one the Prediction check uses; no key
  or account needed). Several symbols are downloaded at the same time, in one batch.
* They are kept in the database (table: quote_cache) for about an hour, so reopening the dashboard
  is instant and Yahoo isn't asked again and again. If Yahoo is down or slow we show the last copy we
  have (even if older), and if there is none the card simply has no chart.
* Symbols Yahoo doesn't know are remembered for a day and skipped, so a wrong guess costs nothing.
* This is display-only. Nothing here is ever written to the GitHub archive.
"""
import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import requests

import settings as S

URL = "https://{host}.finance.yahoo.com/v8/finance/chart/{sym}?range=1mo&interval=1d"
DAYS = 5                    # trading days shown
OK_TTL = 3600               # seconds a good download is reused (settings: charts.cache_minutes)
BAD_TTL = 24 * 3600         # symbols Yahoo says don't exist
ERR_TTL = 300               # temporary failure (rate limit, network): try again after 5 minutes
MAX_FETCH = 80              # most symbols downloaded in one dashboard load


def ttl_ok():
    try:
        return max(1, int(S.get("charts.cache_minutes", 60))) * 60
    except (TypeError, ValueError):
        return OK_TTL


def _now():
    return time.time()


def fetch_one(sym):
    """Download one symbol. Returns (status, data): ('ok', {...}) | ('invalid', None) | ('error', msg)."""
    last = "no reply"
    for attempt, host in enumerate(("query1", "query2", "query1")):
        try:
            r = requests.get(URL.format(host=host, sym=requests.utils.quote(sym, safe="")),
                             headers={"User-Agent": "Mozilla/5.0"}, timeout=12)
        except requests.RequestException as e:
            last = str(e)[:80]
            continue
        if r.status_code == 429:
            last = "rate limited"
            time.sleep(1.0 + attempt)
            continue
        if r.status_code in (404, 400):
            return "invalid", None
        if r.status_code != 200:
            last = f"HTTP {r.status_code}"
            continue
        try:
            res = r.json()["chart"]["result"][0]
            meta = res.get("meta", {})
            off = meta.get("gmtoffset", 0) or 0
            closes = res["indicators"]["quote"][0]["close"]
            pts = []
            for ts, c in zip(res.get("timestamp") or [], closes):
                if c is not None:
                    day = datetime.fromtimestamp(ts + off, tz=timezone.utc).strftime("%Y-%m-%d")
                    if pts and pts[-1][0] == day:
                        pts[-1] = (day, float(c))
                    else:
                        pts.append((day, float(c)))
        except (KeyError, IndexError, TypeError, ValueError):
            return "invalid", None
        if len(pts) < 2:
            return "invalid", None
        return "ok", {"name": meta.get("shortName") or meta.get("longName") or "",
                      "currency": meta.get("currency") or "", "points": pts[-DAYS:]}
    return "error", last


def _summary(data):
    pts = data["points"]
    first, last = pts[0][1], pts[-1][1]
    return {"name": data.get("name", ""), "currency": data.get("currency", ""), "points": pts,
            "last": last, "change_pct": (last / first - 1) * 100 if first else 0.0}


def get_quotes(con, symbols, allow_fetch=True):
    """{symbol: {name, currency, points[(day, close)], last, change_pct}} for every symbol that has
    usable data. Missing/invalid symbols are simply absent. `con` is a database connection."""
    symbols = list(dict.fromkeys(s for s in symbols if s))
    if not symbols:
        return {}
    now, ok_ttl = _now(), ttl_ok()
    rows = {}
    q = ",".join("?" * len(symbols))
    for r in con.execute(f"SELECT symbol, fetched_at, status, data FROM quote_cache WHERE symbol IN ({q})", symbols):
        rows[r["symbol"]] = r
    out, todo = {}, []
    for s in symbols:
        r = rows.get(s)
        if r is None:
            todo.append(s)
            continue
        age = now - (r["fetched_at"] or 0)
        ttl = {"ok": ok_ttl, "invalid": BAD_TTL}.get(r["status"], ERR_TTL)
        if age >= ttl:
            todo.append(s)
        if r["status"] == "ok" and r["data"]:        # use it now, even if stale (refreshed below if possible)
            try:
                out[s] = json.loads(r["data"])
            except ValueError:
                pass
    todo = todo[:MAX_FETCH] if allow_fetch else []
    if todo:
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(fetch_one, todo))
        for s, (status, data) in zip(todo, results):
            if status == "ok":
                out[s] = _summary(data)
                con.execute("INSERT OR REPLACE INTO quote_cache (symbol, fetched_at, status, data) VALUES (?,?,?,?)",
                            (s, now, "ok", json.dumps(out[s])))
            elif status == "invalid":
                out.pop(s, None)
                con.execute("INSERT OR REPLACE INTO quote_cache (symbol, fetched_at, status, data) VALUES (?,?,?,NULL)",
                            (s, now, "invalid"))
            elif s in out:                           # temporary problem: keep showing the older copy,
                con.execute("UPDATE quote_cache SET fetched_at=? WHERE symbol=?",   # try again in ~5 min
                            (now - ok_ttl + ERR_TTL, s))
            else:                                    # temporary problem and nothing older to show
                con.execute("INSERT OR REPLACE INTO quote_cache (symbol, fetched_at, status, data) VALUES (?,?,?,NULL)",
                            (s, now, "error"))
        con.commit()
    return out
