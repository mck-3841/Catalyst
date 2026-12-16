"""Prediction check: did the AI's past market calls come true? Two views:

SECTOR CALLS (below)

For each analysed item with an impact score of at least prediction_check.min_score and a clear
direction (positive or negative), we look at the stock market sectors it named and compare how
each sector's ETF moved against the whole market (SPY) after the publish date:
  * over 1 week (5 trading days) and 1 month (21 trading days)
  * a call is a HIT if the sector beat the market after a 'positive' call, or lagged it after a
    'negative' call.
Prices are daily closes from Yahoo Finance's free chart service (no account or key needed),
cached in the database (table: prices). This is a rough first version: one direction is given per
article, not per sector, and many other things move markets at the same time.

STOCK REACTIONS: an event study (event_study() further down)
For each stock, ETF or commodity the AI named in an article, how did it move right after publication compared with
the whole market? The abnormal return over N trading days is the market-adjusted buy-and-hold return:
    AR(N) = (P[t0+N] / P[t0] - 1)  -  (SPY[t0+N] / SPY[t0] - 1)
t0 = the last close BEFORE the article came out (after the 4 PM Eastern close counts as the next day), measured at
1, 3 and 5 trading days. From these:
  * calibration: is the average absolute move bigger for articles the AI scored 4-5 than for 1-2?
  * direction: did a positive (negative) call come before a positive (negative) abnormal move? The mean of the
    signed 5-day moves gets a t-statistic (is it different from zero?)
  * sources: which outlets' articles are followed by the biggest moves
One measurement per symbol per event day (repeats of the same story are counted once). The AI gives one market
direction per article, not per stock, so the direction test is a rough one.

Refresh prices by hand:   python predict.py
"""
import json
import math
import time
from bisect import bisect_left, bisect_right
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests

import sectors as SECT
import settings as S
from db import connect

HORIZONS = {"1 week": 5, "1 month": 21}
ET = ZoneInfo("America/New_York")
URL = "https://query1.finance.yahoo.com/v8/finance/chart/{t}?range={r}&interval=1d"


def fetch_closes(ticker, rng="2y", timeout=25):
    for attempt, host in enumerate(("query1", "query2", "query1")):
        r = requests.get(URL.format(t=requests.utils.quote(ticker, safe=""), r=rng).replace("query1", host),
                         headers={"User-Agent": "Mozilla/5.0"}, timeout=timeout)
        if r.status_code != 429:
            break
        time.sleep(2 + 3 * attempt)          # Yahoo asks us to slow down: wait and retry
    r.raise_for_status()
    res = r.json()["chart"]["result"][0]
    tz_off = res.get("meta", {}).get("gmtoffset", -18000)
    closes = res["indicators"]["quote"][0]["close"]
    out = []
    for ts, c in zip(res.get("timestamp") or [], closes):
        if c is None:
            continue
        day = datetime.fromtimestamp(ts + tz_off, tz=timezone.utc).strftime("%Y-%m-%d")
        out.append((day, float(c)))
    return out


def refresh_prices(con, force=False, log=print):
    """Download recent daily closes for SPY and the 11 sector ETFs (once a day). Returns a note."""
    if not S.get("prediction_check.enabled", True) and not force:
        return ""
    today = datetime.now().strftime("%Y-%m-%d")
    row = con.execute("SELECT value FROM meta WHERE key='prices_refreshed'").fetchone()
    if row and row[0] == today and not force:
        return ""
    have = con.execute("SELECT COUNT(*) FROM prices").fetchone()[0]
    rng = "3mo" if have > 1000 else "2y"
    tickers = [SECT.BENCHMARK] + [v[0] for v in SECT.SECTORS.values()]
    ok, failed = 0, []
    for t in tickers:
        try:
            rows = fetch_closes(t, rng)
            con.executemany("INSERT OR REPLACE INTO prices (ticker, day, close) VALUES (?,?,?)",
                            [(t, d, c) for d, c in rows])
            ok += 1
        except Exception as e:
            failed.append(f"{t} ({str(e)[:60]})")
    if ok:
        con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('prices_refreshed', ?)", (today,))
    con.commit()
    note = f"prices updated for {ok}/{len(tickers)} ETFs"
    if failed:
        note += "; failed: " + ", ".join(failed[:3])
    try:
        note += "; " + refresh_event_prices(con)
    except Exception as e:                     # the stock reactions view is a bonus: never break a scan
        note += f"; stock prices skipped ({e.__class__.__name__})"
    log(f"  {note}")
    return note


def _series(con):
    data = {}
    for t, d, c in con.execute("SELECT ticker, day, close FROM prices ORDER BY ticker, day"):
        s = data.setdefault(t, ([], []))
        s[0].append(d)
        s[1].append(c)
    return data


def _ret(series, start_day, n):
    """Return over n trading days starting from the last close BEFORE start_day.
    None if not enough data yet."""
    days, closes = series
    i = bisect_left(days, start_day) - 1        # last close before the article came out
    if i < 0 or i + n >= len(days):
        return None, None
    return closes[i + n] / closes[i] - 1, days[i + n]


def evaluate(con, include_demo=False):
    """Returns a list of dict rows, one per (item, sector, horizon)."""
    min_score = int(S.get("prediction_check.min_score", 3))
    data = _series(con)
    spy = data.get(SECT.BENCHMARK)
    if not spy:
        return []
    rows = con.execute(
        """SELECT i.id, i.title, i.source, i.link, i.published, a.impact_score, a.market_direction,
                  a.market_sectors, a.sector_tags, a.demo
           FROM items i JOIN analyses a ON a.item_id = i.id
           WHERE a.shared_from IS NULL AND a.impact_score >= ?
             AND lower(a.market_direction) IN ('positive', 'negative')""", (min_score,)).fetchall()
    out = []
    for r in rows:
        r = dict(r)
        if r["demo"] and not include_demo:
            continue
        local_day = _local_day(r["published"])
        if not local_day:
            continue
        for sector in SECT.tags_for(r):
            series = data.get(SECT.etf(sector))
            if not series:
                continue
            for label, n in HORIZONS.items():
                sr, end_day = _ret(series, local_day, n)
                mr, _ = _ret(spy, local_day, n)
                rec = {"item_id": r["id"], "title": r["title"], "source": r["source"], "link": r["link"],
                       "published": r["published"], "score": r["impact_score"],
                       "call": r["market_direction"].lower(), "sector": sector, "etf": SECT.etf(sector),
                       "horizon": label, "sector_return": sr, "market_return": mr, "relative": None,
                       "result": "waiting", "until": end_day, "demo": r["demo"]}
                if sr is not None and mr is not None:
                    rel = sr - mr
                    rec["relative"] = rel
                    rec["result"] = "hit" if (rel > 0) == (rec["call"] == "positive") else "miss"
                out.append(rec)
    return out


def _local_day(ts):
    try:
        dt = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        # US market time (Eastern, daylight saving included): after the 4 PM close counts from the next day
        et = dt.astimezone(ET)
        if et.hour >= 16:
            et += timedelta(days=1)
        return et.strftime("%Y-%m-%d")
    except (TypeError, ValueError):
        return None




# ================================================================ STOCK REACTIONS (event study)
WINDOWS = (1, 3, 5)                    # trading days after the article
EVENT_LOOKBACK_DAYS = 200              # prices are kept up to date for events this recent
MAX_SYMBOLS_PER_RUN = 60               # Yahoo downloads per daily refresh (the rest follow on later days)
INVALID_RETRY_DAYS = 7                 # a symbol Yahoo doesn't know is tried again after this long
_SKIP = ("^", "=X", "DX-Y")            # indexes, currencies: not things that "react" to one article


def ensure_tables(con):
    con.execute("""CREATE TABLE IF NOT EXISTS price_symbols (
        symbol TEXT PRIMARY KEY, status TEXT, checked TEXT)""")


def _measurable(sym):
    return bool(sym) and sym != SECT.BENCHMARK and not any(x in sym for x in _SKIP)


def events(con, include_demo=False, since=None):
    """One row per (symbol, event day): the first analysed article that named that symbol that day.
    Repeats of a story (analyses shared from another item) are left out."""
    q = """SELECT i.id, i.title, i.source, i.link, i.published, a.impact_score, a.market_direction, a.tickers,
                  a.demo
           FROM items i JOIN analyses a ON a.item_id = i.id
           WHERE a.shared_from IS NULL AND a.tickers IS NOT NULL AND a.tickers NOT IN ('', '[]')"""
    params = []
    if since:
        q += " AND i.published >= ?"
        params.append(since)
    out, seen = [], set()
    for r in con.execute(q + " ORDER BY i.published, i.id", params):
        r = dict(r)
        if r["demo"] and not include_demo:
            continue
        day = _local_day(r["published"])
        if not day:
            continue
        try:
            syms = json.loads(r["tickers"]) or []
        except ValueError:
            continue
        for sym in syms:
            sym = str(sym).strip().upper()
            if not _measurable(sym) or (sym, day) in seen:
                continue
            seen.add((sym, day))
            out.append(dict(r, symbol=sym, event_day=day))
    return out


def _close_on_or_before(series, day):
    days, closes = series
    i = bisect_right(days, day) - 1
    return closes[i] if i >= 0 else None


def abnormal_returns(stock, market, event_day, windows=WINDOWS):
    """{N: AR(N) or None} for one event. stock/market: (days, closes) sorted by day."""
    days, closes = stock
    i = bisect_left(days, event_day) - 1          # last close before the event day
    out = {n: None for n in windows}
    if i < 0:
        return out
    m0 = _close_on_or_before(market, days[i])
    for n in windows:
        if i + n >= len(days) or not closes[i] or not m0:
            continue
        m1 = _close_on_or_before(market, days[i + n])
        if not m1:
            continue
        out[n] = (closes[i + n] / closes[i] - 1) - (m1 / m0 - 1)
    return out


def event_study(con, include_demo=False):
    """Every measurable event with its abnormal returns, plus summary tables. Returns a dict:
      rows:        one dict per event (title, source, symbol, score, call, ar1, ar3, ar5, hit)
      summary:     events, measured, mean_abs_ar3, hit_rate, hits, calls, mean_signed_ar5, t_stat
      by_score:    [{score, events, mean_abs_ar3, median_abs_ar3}] for impact scores 1-5
      by_source:   [{source, events, mean_abs_ar3, hit_rate}] for sources with 3+ measured events"""
    ensure_tables(con)
    data = _series(con)
    spy = data.get(SECT.BENCHMARK)
    rows = []
    for e in events(con, include_demo=include_demo):
        series = data.get(e["symbol"])
        ar = abnormal_returns(series, spy, e["event_day"]) if (series and spy) else {n: None for n in WINDOWS}
        call = str(e["market_direction"] or "").lower()
        sign = 1 if call == "positive" else -1 if call == "negative" else None
        hit = None
        if sign is not None and ar[5] is not None:
            hit = (ar[5] > 0) == (sign > 0)
        rows.append({"item_id": e["id"], "title": e["title"], "source": e["source"], "link": e["link"],
                     "published": e["published"], "event_day": e["event_day"], "symbol": e["symbol"],
                     "score": int(e["impact_score"] or 1), "call": call or "-", "sign": sign,
                     "ar1": ar[1], "ar3": ar[3], "ar5": ar[5], "hit": hit, "demo": e["demo"]})
    return {"rows": rows, **summarise(rows)}


def _mean(xs):
    return sum(xs) / len(xs) if xs else None


def _median(xs):
    xs = sorted(xs)
    n = len(xs)
    if not n:
        return None
    return xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2


def t_stat(xs):
    """One-sample t-statistic of the mean against zero (None with fewer than 3 values or no spread)."""
    n = len(xs)
    if n < 3:
        return None
    m = sum(xs) / n
    var = sum((x - m) ** 2 for x in xs) / (n - 1)
    return m / math.sqrt(var / n) if var > 0 else None


def summarise(rows):
    measured = [r for r in rows if r["ar3"] is not None]
    directional = [r for r in rows if r["hit"] is not None]
    signed = [r["sign"] * r["ar5"] for r in rows if r["sign"] is not None and r["ar5"] is not None]
    summary = {"events": len(rows), "measured": len(measured),
               "mean_abs_ar3": _mean([abs(r["ar3"]) for r in measured]),
               "calls": len(directional), "hits": sum(1 for r in directional if r["hit"]),
               "hit_rate": (sum(1 for r in directional if r["hit"]) / len(directional)) if directional else None,
               "mean_signed_ar5": _mean(signed), "t_stat": t_stat(signed)}
    by_score = []
    for sc in range(1, 6):
        xs = [abs(r["ar3"]) for r in measured if r["score"] == sc]
        by_score.append({"score": sc, "events": len(xs), "mean_abs_ar3": _mean(xs), "median_abs_ar3": _median(xs)})
    by_source = []
    for src in sorted({r["source"] for r in measured}):
        mine = [r for r in measured if r["source"] == src]
        if len(mine) < 3:
            continue
        dirs = [r for r in mine if r["hit"] is not None]
        by_source.append({"source": src, "events": len(mine), "mean_abs_ar3": _mean([abs(r["ar3"]) for r in mine]),
                          "hit_rate": (sum(1 for r in dirs if r["hit"]) / len(dirs)) if dirs else None})
    by_source.sort(key=lambda x: -x["mean_abs_ar3"])
    return {"summary": summary, "by_score": by_score, "by_source": by_source}


def symbols_needing_prices(con, today=None):
    """Symbols from recent events whose 5-day window isn't fully covered by stored prices yet, newest events first
    (symbols Yahoo didn't recognise in the last INVALID_RETRY_DAYS days are skipped)."""
    ensure_tables(con)
    today = today or datetime.now(ET).strftime("%Y-%m-%d")
    since = (datetime.now(timezone.utc) - timedelta(days=EVENT_LOOKBACK_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    retry = (datetime.now(timezone.utc) - timedelta(days=INVALID_RETRY_DAYS)).strftime("%Y-%m-%d")
    invalid = {r[0] for r in con.execute("SELECT symbol FROM price_symbols WHERE status='invalid' AND checked >= ?",
                                         (retry,))}
    data = _series(con)
    todo = []
    for e in sorted(events(con, since=since), key=lambda e: e["event_day"], reverse=True):
        sym = e["symbol"]
        if sym in invalid or sym in todo:
            continue
        series = data.get(sym)
        if series is None:
            todo.append(sym)
            continue
        ar = abnormal_returns(series, data.get(SECT.BENCHMARK) or ([], []), e["event_day"])
        last = series[0][-1]
        if ar[5] is None and last < today:      # window not complete yet and there may be newer closes
            todo.append(sym)
    return todo


def refresh_event_prices(con, limit=MAX_SYMBOLS_PER_RUN, fetcher=None, pause=0.3):
    """Download daily closes for the symbols the event study is waiting on. Returns a short note."""
    fetcher = fetcher or fetch_closes
    todo = symbols_needing_prices(con)[:limit]
    have = {r[0] for r in con.execute("SELECT DISTINCT ticker FROM prices")}
    ok, bad = 0, 0
    now = datetime.now(ET).strftime("%Y-%m-%d")
    for k, sym in enumerate(todo):
        if k and pause:
            time.sleep(pause)
        try:
            rows = fetcher(sym, "1mo" if sym in have else "6mo", timeout=15)
        except requests.HTTPError as e:
            status = "invalid" if getattr(e.response, "status_code", 0) in (400, 404) else "error"
            con.execute("INSERT OR REPLACE INTO price_symbols (symbol, status, checked) VALUES (?,?,?)",
                        (sym, status, now))
            bad += 1
            continue
        except (KeyError, IndexError, TypeError, ValueError):          # no chart data for this symbol
            con.execute("INSERT OR REPLACE INTO price_symbols (symbol, status, checked) VALUES (?,?,?)",
                        (sym, "invalid", now))
            bad += 1
            continue
        except Exception:
            bad += 1
            continue
        con.executemany("INSERT OR REPLACE INTO prices (ticker, day, close) VALUES (?,?,?)",
                        [(sym, d, c) for d, c in rows])
        con.execute("INSERT OR REPLACE INTO price_symbols (symbol, status, checked) VALUES (?,?,?)", (sym, "ok", now))
        ok += 1
    con.commit()
    return f"stock reaction prices: {ok} updated, {bad} failed, {len(symbols_needing_prices(con))} still waiting"

if __name__ == "__main__":
    con = connect()
    print(refresh_prices(con, force=True) or "prices already up to date")
    res = evaluate(con)
    done = [r for r in res if r["result"] != "waiting"]
    hits = sum(r["result"] == "hit" for r in done)
    print(f"{len(res)} sector calls checked, {len(done)} with enough price data, "
          f"{hits} hits" + (f" ({100 * hits / len(done):.0f}%)" if done else ""))
