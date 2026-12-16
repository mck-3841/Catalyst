"""AI spending cap. Every xAI call's token usage is priced and saved (table ai_usage).

When the month's (or the day's) spending reaches the cap set on the admin Settings page, AI calls stop:
scans still fetch and store articles, but analysis, story checks and the briefing are skipped. Items
that were never analysed are picked up by the next scan once there is room again, so nothing is lost.
"""
import os
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import appstate

ET = ZoneInfo("America/New_York")
_override = os.getenv("CATALYST_BUDGET_OVERRIDE", "") == "1"
_record_failed = False          # set when a call's cost could not be saved: AI calls stop (fail closed)
MIN_PRICE = 0.01                # dollars per 1M tokens; a price can't be set to 0 to switch the cap off


class BudgetPaused(RuntimeError):
    pass


def _con():
    from db import connect
    con = connect()
    ensure(con)
    return con


def ensure(con):
    con.execute("""CREATE TABLE IF NOT EXISTS ai_usage (
        id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, day_et TEXT, model TEXT, kind TEXT,
        prompt_tokens INTEGER, cached_tokens INTEGER, output_tokens INTEGER, cost REAL)""")
    con.execute("CREATE INDEX IF NOT EXISTS ai_usage_day ON ai_usage(day_et)")


def _price(b, key, default):
    try:
        return max(MIN_PRICE, float(b.get(key, default)))
    except (TypeError, ValueError):
        return default


def prices():
    b = appstate.get("budget", {})
    return _price(b, "price_input", 0.30), _price(b, "price_output", 0.50), _price(b, "price_cached", 0.075)


def _get(obj, name, default=0):
    if obj is None:
        return default
    v = obj.get(name) if isinstance(obj, dict) else getattr(obj, name, default)
    return v if v is not None else default


def tokens(usage):
    """(prompt, cached, output) from an OpenAI-style usage object. Reasoning tokens (grok-3-mini
    'thinks' first) are billed as output; when they are not already inside completion_tokens they are added."""
    prompt = int(_get(usage, "prompt_tokens"))
    comp = int(_get(usage, "completion_tokens"))
    total = int(_get(usage, "total_tokens")) or (prompt + comp)
    cached = int(_get(_get(usage, "prompt_tokens_details", None), "cached_tokens"))
    reasoning = int(_get(_get(usage, "completion_tokens_details", None), "reasoning_tokens"))
    out = comp
    if reasoning and total >= prompt + comp + reasoning:
        out = comp + reasoning
    return prompt, min(cached, prompt), out


def cost_of(prompt, cached, out):
    p_in, p_out, p_cached = prices()
    return ((prompt - cached) * p_in + cached * p_cached + out * p_out) / 1_000_000


def estimate(prompt_chars, max_output_tokens):
    """Worst-case cost of one call before it is sent: about 3 characters per input token (generous) and
    every allowed output token used."""
    p_in, p_out, _ = prices()
    return (prompt_chars / 3 * p_in + max_output_tokens * p_out) / 1_000_000


RECORD_TRIES = 5                # saving a call's cost is retried this many times when the database is busy
RECORD_WAIT = (0.5, 1.0, 2.0, 4.0)   # seconds between tries


def _is_busy(e):
    msg = str(e).lower()
    return "locked" in msg or "busy" in msg


def _save_usage(row):
    con = None
    try:
        con = _con()
        con.execute("INSERT INTO ai_usage (ts, day_et, model, kind, prompt_tokens, cached_tokens, output_tokens, cost) "
                    "VALUES (?,?,?,?,?,?,?,?)", row)
        con.commit()
    finally:
        if con is not None:
            con.close()


def record(usage, model="", kind="chat"):
    """Save one call's usage. Returns its estimated cost in dollars. If the database is busy (locked by
    another write), saving is retried a few times. If it still can't be saved, AI calls stop for the rest
    of this run, because spending that isn't counted could pass the cap unnoticed."""
    global _record_failed
    prompt, cached, out = tokens(usage)
    cost = cost_of(prompt, cached, out)
    now = datetime.now(timezone.utc)
    row = (now.strftime("%Y-%m-%dT%H:%M:%SZ"), now.astimezone(ET).strftime("%Y-%m-%d"), model, kind,
           prompt, cached, out, cost)
    err = None
    attempt = 0
    for attempt in range(RECORD_TRIES):
        try:
            _save_usage(row)
            err = None
            break
        except Exception as e:
            err = e
            if not _is_busy(e) or attempt == RECORD_TRIES - 1:
                break
            time.sleep(RECORD_WAIT[min(attempt, len(RECORD_WAIT) - 1)])
    if err is not None:
        tries = attempt + 1
        word = "try" if tries == 1 else "tries"
        _record_failed = True
        print(f"   ! could not record AI usage after {tries} {word} ({err}); "
              "AI calls are stopped for the rest of this run")
        try:
            import alerts
            alerts.send("usage_record_failed",
                        f"The cost of an AI call could not be saved to the database after {tries} {word} ({err}). "
                        "This is not a spending cap: this does not mean a cap was reached. To keep spending "
                        "counted, AI calls were stopped for the rest of this run. Articles are still saved and "
                        "will be analysed by a later scan. If this keeps happening, check the data disk (fly logs).")
        except Exception:
            pass
        return cost
    try:
        _check_thresholds()
    except Exception as e:
        print(f"   (spending alert check failed: {e})")
    return cost


def spent(con=None):
    """(month_to_date, today) in dollars, Eastern time."""
    own = con is None
    con = con or _con()
    today = datetime.now(ET).strftime("%Y-%m-%d")
    month = today[:7]
    m = con.execute("SELECT coalesce(SUM(cost),0) FROM ai_usage WHERE substr(day_et,1,7)=?", (month,)).fetchone()[0]
    d = con.execute("SELECT coalesce(SUM(cost),0) FROM ai_usage WHERE day_et=?", (today,)).fetchone()[0]
    if own:
        con.close()
    return float(m), float(d)


def status(con=None):
    b = appstate.get("budget", {})
    mcap, dcap = float(b.get("monthly_cap") or 0), float(b.get("daily_cap") or 0)
    m, d = spent(con)
    over_m = mcap > 0 and m >= mcap
    over_d = dcap > 0 and d >= dcap
    return {"month": m, "today": d, "monthly_cap": mcap, "daily_cap": dcap,
            "month_pct": (m / mcap) if mcap else 0.0, "day_pct": (d / dcap) if dcap else 0.0,
            "over": over_m or over_d, "over_month": over_m, "over_day": over_d,
            "override_once": bool(b.get("override_once"))}


def _check_thresholds():
    st = status()
    month = datetime.now(ET).strftime("%Y-%m")
    import alerts
    if st["monthly_cap"] and st["month_pct"] >= 0.8 and appstate.get(f"budget_alerted.{month}_80") is not True:
        appstate.update(f"budget_alerted.{month}_80", True)
        alerts.send("budget_80", f"Month-to-date AI spending is ${st['month']:.2f} of your ${st['monthly_cap']:.2f} cap.")
    if st["over"]:
        key = f"budget_alerted.{month}_100" if st["over_month"] else f"budget_alerted.{datetime.now(ET):%Y-%m-%d}_day"
        if appstate.get(key) is not True:
            appstate.update(key, True)
            which = (f"monthly cap ${st['monthly_cap']:.2f} (spent ${st['month']:.2f})" if st["over_month"]
                     else f"daily cap ${st['daily_cap']:.2f} (spent ${st['today']:.2f} today)")
            alerts.send("budget_100", f"AI analysis is paused: the {which} was reached. Scans still save new "
                                      "articles; they are analysed once you raise the cap, allow one scan over it, "
                                      "or the next month (or day) starts. Change it on the Settings page.")


def begin_scan():
    """Called when a scan starts. Returns True if AI calls are allowed for this scan."""
    global _override
    st = status()
    if not st["over"]:
        return True
    if st["override_once"]:
        appstate.update("budget.override_once", False)
        _override = True
        print("   AI spending cap reached, but 'Allow one scan over the cap' was used: analysing this time.")
        return True
    return False


def guard(next_cost=0.0):
    """Raise BudgetPaused if AI calls must stop now. next_cost = worst-case cost of the call about to be
    sent (estimate()); the call is refused when it could take spending past a cap."""
    if _record_failed:
        raise BudgetPaused("AI spending could not be recorded, so AI calls are stopped for this run")
    if _override:
        return
    st = status()
    if st["over"]:
        raise BudgetPaused("AI spending cap reached; analysis is paused (see Settings)")
    if next_cost > 0:
        if st["monthly_cap"] and st["month"] + next_cost > st["monthly_cap"]:
            raise BudgetPaused("the next AI call could pass the monthly spending cap; analysis is paused")
        if st["daily_cap"] and st["today"] + next_cost > st["daily_cap"]:
            raise BudgetPaused("the next AI call could pass the daily spending cap; analysis is paused")


def history(days=31, con=None):
    own = con is None
    con = con or _con()
    since = (datetime.now(ET) - timedelta(days=days)).strftime("%Y-%m-%d")
    rows = con.execute("SELECT day_et, SUM(cost), COUNT(*), SUM(prompt_tokens), SUM(output_tokens) FROM ai_usage "
                       "WHERE day_et >= ? GROUP BY day_et ORDER BY day_et", (since,)).fetchall()
    if own:
        con.close()
    return [tuple(r) for r in rows]
