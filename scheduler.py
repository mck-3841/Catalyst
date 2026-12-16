"""Scan schedule for Catalyst, started by start.sh next to the dashboard.

Runs inside the same machine as the dashboard, started by start.sh:
  * a full scan at 7:00 and 17:00 Eastern time (SCAN_TIMES, TZ)
  * a price refresh every hour (QUOTE_REFRESH_MINUTES) so read-only guests, who never download
    prices themselves, still see up-to-date 5-day charts
Everything is printed to stdout, so `fly logs` shows it.

Settings (environment variables, all optional):
  SCAN_TIMES="07:00,17:00"   TZ="America/New_York"   QUOTE_REFRESH_MINUTES=60
  CATCHUP_MINUTES=90   (after a restart, run a scan that was due in the last 90 minutes and missed)
  BACKUP_TIME="02:00"  nightly backup (manage.py backup) and GitHub token check, Eastern time; "off" to disable
  SCAN_TIMEOUT_MINUTES=90   a scan still running after this long is stopped (and you get an alert)
"""
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

APP_DIR = Path(__file__).resolve().parent
TZ = ZoneInfo(os.getenv("TZ") or "America/New_York")
ALREADY_RUNNING = 75          # scan.py's exit code when another scan holds the lock


def log(msg):
    print(f"[scheduler {datetime.now(TZ):%Y-%m-%d %H:%M:%S %Z}] {msg}", flush=True)


def scan_times():
    out = []
    for part in (os.getenv("SCAN_TIMES") or "07:00,17:00").split(","):
        try:
            h, m = part.strip().split(":")
            out.append((int(h), int(m)))
        except ValueError:
            log(f"ignoring bad SCAN_TIMES entry {part!r}")
    return sorted(out) or [(7, 0), (17, 0)]


def next_run(now):
    for add in range(0, 3):
        day = (now + timedelta(days=add)).date()
        for h, m in scan_times():
            t = datetime(day.year, day.month, day.day, h, m, tzinfo=TZ)
            if t > now:
                return t
    return now + timedelta(hours=12)


def last_due(now):
    best = None
    for add in (0, -1):
        day = (now + timedelta(days=add)).date()
        for h, m in scan_times():
            t = datetime(day.year, day.month, day.day, h, m, tzinfo=TZ)
            if t <= now and (best is None or t > best):
                best = t
    return best


def last_scan_finished():
    try:
        sys.path.insert(0, str(APP_DIR))
        from db import connect
        con = connect()
        row = con.execute("SELECT MAX(finished_at) FROM runs").fetchone()
        con.close()
        if row and row[0]:
            return datetime.strptime(row[0], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except Exception as e:
        log(f"could not read the last scan time ({e})")
    return None


def run_scan(reason):
    log(f"starting scan ({reason})")
    t0 = time.monotonic()
    limit = max(10, int(os.getenv("SCAN_TIMEOUT_MINUTES") or 90)) * 60
    try:
        proc = subprocess.run([sys.executable, "-u", str(APP_DIR / "scan.py")], cwd=APP_DIR, timeout=limit)
        log(f"scan finished with exit code {proc.returncode} in {int(time.monotonic() - t0)}s")
        if proc.returncode == ALREADY_RUNNING:
            log("another scan (started from the dashboard) was already running; this one was skipped")
        elif proc.returncode != 0:
            _alert("scan_failed", f"The {reason} scan ended with exit code {proc.returncode}. See: fly logs")
    except subprocess.TimeoutExpired:
        log(f"scan stopped: still running after {limit // 60} minutes")
        _alert("scan_failed", f"The {reason} scan was still running after {limit // 60} minutes and was stopped. "
                              "A source may be very slow; check Admin, Source health and fly logs.")
    except Exception as e:
        log(f"scan could not start: {e}")
        _alert("scan_failed", f"The {reason} scan could not start: {e}")


def _alert(kind, detail):
    try:
        sys.path.insert(0, str(APP_DIR))
        import alerts
        alerts.send(kind, detail)
    except Exception as e:
        log(f"(alert failed: {e})")


def backup_time():
    v = (os.getenv("BACKUP_TIME") or "02:00").strip().lower()
    if v in ("off", "none", "false", ""):
        return None
    try:
        h, m = v.split(":")
        return int(h), int(m)
    except ValueError:
        log(f"ignoring bad BACKUP_TIME {v!r}; using 02:00")
        return 2, 0


def next_backup(now):
    bt = backup_time()
    if not bt:
        return None
    t = datetime(now.year, now.month, now.day, bt[0], bt[1], tzinfo=TZ)
    return t if t > now else t + timedelta(days=1)


def run_backup():
    log("nightly backup starting")
    try:
        proc = subprocess.run([sys.executable, "-u", str(APP_DIR / "manage.py"), "backup"], cwd=APP_DIR, timeout=1800)
        log(f"backup finished with exit code {proc.returncode}")
    except Exception as e:
        log(f"backup could not run: {e}")
        _alert("backup_failed", f"The nightly backup could not run: {e}")
    try:
        sys.path.insert(0, str(APP_DIR))
        import backup
        for line in backup.check_token(alert=True):
            log("token check: " + line)
    except Exception as e:
        log(f"token check skipped ({e})")


def check_disk():
    try:
        sys.path.insert(0, str(APP_DIR))
        import health
        d = health.disk()
        if d and d["low"]:
            log(f"data disk is nearly full: {health.disk_text(d)}")
            _alert("disk_low", f"The data disk has {health.disk_text(d)}. When it fills up, scans and backups "
                               "fail. Make it bigger with: fly volumes extend <volume id> -s 3  (fly volumes list "
                               "shows the id).")
    except Exception as e:
        log(f"disk check skipped ({e})")


def refresh_quotes():
    """Download prices for the symbols on recent cards (same rules as the dashboard). No AI calls."""
    try:
        sys.path.insert(0, str(APP_DIR))
        import quotes as QUOTES
        import tickers as TICK
        from db import connect
        con = connect()
        rows = con.execute(
            """SELECT i.title, substr(coalesce(i.content, i.feed_summary, ''), 1, 4000) AS text, a.*
               FROM items i JOIN analyses a ON a.item_id = i.id
               WHERE coalesce(i.screened_out, 0) = 0 ORDER BY i.published DESC LIMIT 300""").fetchall()
        syms = []
        for r in rows:
            r = dict(r)
            raw = r.get("tickers")
            if raw:
                syms += TICK.normalise(raw)
            else:
                primary = " ".join(str(r.get(k) or "") for k in ("title", "summary", "key_finding", "market_sectors", "market_notes"))
                body = " ".join(str(r.get(k) or "") for k in ("text", "industries", "global_economy"))
                syms += TICK.detect(primary, body)
        syms = list(dict.fromkeys(syms))
        got = {}
        for i in range(0, len(syms), QUOTES.MAX_FETCH):
            got.update(QUOTES.get_quotes(con, syms[i:i + QUOTES.MAX_FETCH]))
        con.close()
        log(f"prices checked for {len(syms)} symbols ({len(got)} with data)")
    except Exception as e:
        log(f"price refresh skipped ({e})")


def main():
    every = max(5, int(os.getenv("QUOTE_REFRESH_MINUTES") or 60)) * 60
    catchup = int(os.getenv("CATCHUP_MINUTES") or 90)
    times = ", ".join(f"{h:02d}:{m:02d}" for h, m in scan_times())
    log(f"scans at {times} {TZ.key}; prices every {every // 60} min")

    now = datetime.now(TZ)
    due = last_due(now)
    done = last_scan_finished()
    if due and done is not None and now - due <= timedelta(minutes=catchup) and done < due.astimezone(timezone.utc):
        run_scan(f"catching up on the {due:%H:%M} scan missed during a restart")

    next_quotes = time.monotonic() + 60          # first price refresh a minute after start
    nxt = next_run(datetime.now(TZ))
    nbk = next_backup(datetime.now(TZ))
    log(f"next scan {nxt:%a %b %d %H:%M %Z}" + (f"; next backup {nbk:%a %b %d %H:%M %Z}" if nbk else "; backups off"))
    while True:
        now = datetime.now(TZ)
        if nbk and now >= nbk:
            run_backup()
            nbk = next_backup(datetime.now(TZ))
            log(f"next backup {nbk:%a %b %d %H:%M %Z}")
            continue
        if now >= nxt:
            run_scan(f"scheduled {nxt:%H:%M}")
            nxt = next_run(datetime.now(TZ))
            log(f"next scan {nxt:%a %b %d %H:%M %Z}")
            continue
        if time.monotonic() >= next_quotes:
            refresh_quotes()
            check_disk()
            next_quotes = time.monotonic() + every
        time.sleep(max(1, min(30, (nxt - now).total_seconds())))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
