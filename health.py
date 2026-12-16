"""Source health: which feeds keep failing, and which have gone quiet.
Used by the dashboard's Source health panel and the scan summary."""
from datetime import datetime, timedelta, timezone

import config
import settings as S


def _dt(ts):
    try:
        return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def report(con):
    """List of dicts, one per enabled feed, with a 'status' of ok / failing / stale / new."""
    fail_n = int(S.get("source_health.failing_scans", 3))
    stale_days = int(S.get("source_health.stale_days", 14))
    now = datetime.now(timezone.utc)
    stale_cut = now - timedelta(days=stale_days)
    rows = {r["source"]: dict(r) for r in con.execute("SELECT * FROM feed_health")}
    last_item = {r[0]: r[1] for r in con.execute("SELECT source, MAX(fetched_at) FROM items GROUP BY source")}
    out = []
    for src in config.load_sources():
        h = rows.get(src["name"], {"source": src["name"]})
        stale_cut = now - timedelta(days=src.get("stale_days") or stale_days)     # a source may set its own
        newest = _dt(h.get("newest_entry"))
        last_new = _dt(h.get("last_new_item")) or _dt(last_item.get(src["name"]))
        first = _dt(h.get("first_checked"))
        status, why = "ok", ""
        if not h.get("last_checked"):
            status, why = "new", "not checked yet"
        elif str(h.get("last_error") or "").startswith("skipped:"):
            status, why = "warning", str(h["last_error"])          # e.g. an API key that isn't set yet
        elif (h.get("consecutive_failures") or 0) >= fail_n:
            status, why = "failing", f"failed the last {h['consecutive_failures']} scans: {h.get('last_error') or ''}"
        elif newest and newest < stale_cut:
            status, why = "stale", f"newest item in the feed is from {newest:%b %d, %Y}"
        elif not newest and first and first < stale_cut and (not last_new or last_new < stale_cut):
            status, why = "stale", "no new items in the last %d days" % stale_days
        elif (h.get("consecutive_failures") or 0) > 0:
            status, why = "warning", f"failed the last {h['consecutive_failures']} scan(s): {h.get('last_error') or ''}"
        out.append({"source": src["name"], "category": src["category"], "feed_url": src["feed_url"],
                     "status": status, "why": why[:200], "failures_in_a_row": h.get("consecutive_failures") or 0,
                     "total_failures": h.get("total_failures") or 0, "items_in_feed": h.get("entries_last"),
                     "newest_item": h.get("newest_entry"), "last_new_item": h.get("last_new_item") or last_item.get(src["name"]),
                     "last_ok": h.get("last_ok")})
    order = {"failing": 0, "stale": 1, "warning": 2, "new": 3, "ok": 4}
    return sorted(out, key=lambda r: (order[r["status"]], r["source"]))


def disk():
    """Space on the data disk: {"free": bytes, "total": bytes, "used_pct": 0-100, "low": bool}.
    Low = under 15% or under 200 MB free (the database, archive copy and backups all live there)."""
    import shutil
    try:
        u = shutil.disk_usage(config.DATA_DIR)
    except OSError:
        return None
    used_pct = 100.0 * (u.total - u.free) / u.total if u.total else 0.0
    return {"free": u.free, "total": u.total, "used_pct": used_pct,
            "low": u.free < 200 * 1024 * 1024 or used_pct > 85}


def disk_text(d):
    return (f"{d['free'] / 1024 ** 3:.2f} GB free of {d['total'] / 1024 ** 3:.2f} GB "
            f"({d['used_pct']:.0f}% used)") if d else "unknown"


def flagged(con):
    return [r for r in report(con) if r["status"] in ("failing", "stale")]
