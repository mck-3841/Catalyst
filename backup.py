"""Nightly backup of Catalyst's data to a separate PRIVATE GitHub repository (BACKUP_REPO).

Run by the scheduler at about 2:00 Eastern, or by hand:  python manage.py backup [--no-push] | check-token

What goes in each snapshot (a folder such as daily/2026-12-10/):
  news.db.gz          a consistent copy of the database (SQLite backup API, safe while scans run), with the
                      rebuildable parts removed to keep it small: the 5-day price cache (quote_cache, refilled
                      within an hour) and the full-text search index (items_fts, rebuilt automatically the
                      first time the restored database is opened). Everything else is kept.
  settings.yaml, sources.yaml, admin_settings.json (spending cap, prices), invites.json (invite labels,
  dates and HASHED codes only), activity.jsonl (sign-in log), manifest.json.
NEVER included: secrets (.env / Fly secrets), the session secret, signed-in sessions, and the two-step
sign-in (TOTP) seed and recovery codes. Leaving the TOTP seed out is deliberate: a stolen backup can't be
used to make admin codes. After a restore, set up two-step sign-in again (README: Restore from a backup).

Retention: 7 daily and 4 weekly snapshots. Each night the repo is replaced by ONE new commit with no
parent (an "orphan" commit, force-pushed), so its history never grows: only the 11 snapshots exist.

Secrets: BACKUP_REPO (e.g. mrgerbert/catalyst-backups) and BACKUP_TOKEN, or ARCHIVE_TOKEN if your
fine-grained token covers both repositories (Contents: read and write).
Without BACKUP_REPO, snapshots are kept on the data disk only (<data>/backups/snapshots/, last 7).
"""
import gzip
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import config

ET = ZoneInfo("America/New_York")
KEEP_DAILY, KEEP_WEEKLY = 7, 4
DROP_TABLES = ["quote_cache"]                     # emptied (the table stays; refilled within the hour)
FTS = ["items_fts"]                               # dropped with its triggers; rebuilt by db.connect()
EXTRA_FILES = [  # (file on the data disk, name in the snapshot)
    (config.SETTINGS_FILE, "settings.yaml"),
    (config.SOURCES_FILE, "sources.yaml"),
    (config.DATA_DIR / "admin_settings.json", "admin_settings.json"),
    (config.DATA_DIR / "auth" / "invites.json", "invites.json"),
    (config.DATA_DIR / "auth" / "activity.jsonl", "activity.jsonl"),
]


def _env(n):
    return (os.getenv(n) or "").strip()


def repo_slug():
    """owner/name from BACKUP_REPO ('' if unset or not a plain GitHub owner/name)."""
    s = _env("BACKUP_REPO").replace("https://github.com/", "").removesuffix(".git").strip("/")
    return s if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", s) else ""


def token():
    return _env("BACKUP_TOKEN") or _env("ARCHIVE_TOKEN")


def log(msg):
    print(f"[backup {datetime.now(ET):%Y-%m-%d %H:%M:%S %Z}] {msg}", flush=True)


# ---------------------------------------------------------------- snapshot
def snapshot_db(dest_gz):
    """Consistent, slimmed, gzipped copy of the database. Returns (raw_bytes, gz_bytes, counts)."""
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td) / "news.db"
        src = sqlite3.connect(config.DB_PATH, timeout=60)
        dst = sqlite3.connect(tmp)
        src.backup(dst)                           # safe even while a scan is writing
        src.close()
        for t in FTS:
            for (name,) in dst.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND sql LIKE ?",
                                       (f"%{t}%",)).fetchall():
                dst.execute(f'DROP TRIGGER IF EXISTS "{name}"')
            dst.execute(f'DROP TABLE IF EXISTS "{t}"')
        for t in DROP_TABLES:
            if dst.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (t,)).fetchone():
                dst.execute(f'DELETE FROM "{t}"')
        dst.commit()
        counts = {}
        for t in ("items", "analyses", "briefings", "story_updates"):
            try:
                counts[t] = dst.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            except sqlite3.OperationalError:
                pass
        dst.execute("VACUUM")
        ok = dst.execute("PRAGMA integrity_check").fetchone()[0]
        dst.close()
        if ok != "ok":
            raise RuntimeError(f"the copy failed its integrity check ({ok})")
        raw = tmp.stat().st_size
        with open(tmp, "rb") as fi, gzip.open(dest_gz, "wb", compresslevel=9) as fo:
            shutil.copyfileobj(fi, fo)
    return raw, Path(dest_gz).stat().st_size, counts


def build_snapshot(folder):
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    raw, gz, counts = snapshot_db(folder / "news.db.gz")
    files = ["news.db.gz"]
    for src, name in EXTRA_FILES:
        if Path(src).exists():
            shutil.copy2(src, folder / name)
            files.append(name)
    manifest = {"created": datetime.now(ET).isoformat(timespec="seconds"), "db_raw_bytes": raw,
                "db_gz_bytes": gz, "counts": counts, "files": files,
                "not_included": ["secrets", "session secret", "signed-in sessions", "TOTP seed and recovery codes"],
                "rebuilt_on_restore": ["items_fts (search index)", "quote_cache (5-day prices)"]}
    (folder / "manifest.json").write_text(json.dumps(manifest, indent=2))
    return manifest


# ---------------------------------------------------------------- git helpers
def _git_env():
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["CATALYST_GIT_TOKEN"] = token()
    # the token only ever lives in this process's environment, never on disk or in a command line
    env.update({"GIT_CONFIG_COUNT": "2",
                "GIT_CONFIG_KEY_0": "credential.helper", "GIT_CONFIG_VALUE_0": "",
                "GIT_CONFIG_KEY_1": "credential.https://github.com.helper",
                "GIT_CONFIG_VALUE_1": '!f() { test "$1" = get && echo username=x-access-token && '
                                      'echo "password=$CATALYST_GIT_TOKEN"; }; f'})
    return env


def git(cwd, *args, timeout=300):
    return subprocess.run(["git", *args], cwd=cwd, env=_git_env(), capture_output=True, text=True, timeout=timeout)


def _first(p):
    return ((p.stderr or p.stdout or "").strip().splitlines() or ["(no message)"])[-1][:200]


README = """# Catalyst backups (private)

Made automatically every night by Catalyst. This repository always holds exactly one commit (it is
replaced each night), so it never grows: 7 daily snapshots in `daily/` and 4 weekly ones in `weekly/`.

Each snapshot folder has `news.db.gz` (the database), your settings, sources, spending cap, invite list
(codes are stored hashed) and the sign-in log. Secrets, the session secret and the two-step sign-in seed
are never included. To restore, on the server run:

    python /app/manage.py restore --list
    python /app/manage.py restore --snapshot daily/YYYY-MM-DD
"""


def _prune(base, sub, keep):
    d = base / sub
    if not d.exists():
        return []
    snaps = sorted([p for p in d.iterdir() if p.is_dir()], key=lambda p: p.name, reverse=True)
    for old in snaps[keep:]:
        shutil.rmtree(old)
    return [p.name for p in snaps[:keep]]


def push_to_github(snapshot_dir, today):
    slug = repo_slug()
    if not token():
        raise RuntimeError("no token: set BACKUP_TOKEN (or ARCHIVE_TOKEN covering the backup repo)")
    url = f"https://github.com/{slug}.git"
    with tempfile.TemporaryDirectory() as td:
        work = Path(td) / "repo"
        c = git(td, "clone", "-q", "--depth", "1", url, "repo")
        if c.returncode != 0:
            msg = _first(c)
            if "empty repository" in msg.lower() and work.exists():
                pass
            elif any(k in msg for k in ("not found", "Repository not found", "Authentication", "403", "401")):
                raise RuntimeError(f"could not open github.com/{slug} ({msg}). Check BACKUP_REPO and that the token "
                                   "includes this repository with Contents read and write.")
            else:
                raise RuntimeError(f"git clone failed ({msg})")
        if not (work / ".git").exists():
            work.mkdir(exist_ok=True)
            git(work, "init", "-q")
            git(work, "remote", "add", "origin", url)
        # always work from the latest "main" (whatever the repo's default branch is called)
        f = git(work, "fetch", "-q", "--depth", "1", "origin", "main")
        if f.returncode == 0:
            git(work, "checkout", "-q", "-f", "-B", "main", "FETCH_HEAD")
        # today's daily snapshot (replaces an earlier one from the same day)
        dest = work / "daily" / today
        if dest.exists():
            shutil.rmtree(dest)
        shutil.copytree(snapshot_dir, dest)
        # weekly: keep one copy a week (when the newest weekly is 7+ days old, or there is none)
        wdir = work / "weekly"
        weeklies = sorted([p.name for p in wdir.iterdir() if p.is_dir()], reverse=True) if wdir.exists() else []
        if not weeklies or (datetime.strptime(today, "%Y-%m-%d") - datetime.strptime(weeklies[0], "%Y-%m-%d")).days >= 7:
            shutil.copytree(snapshot_dir, wdir / today, dirs_exist_ok=True)
        daily = _prune(work, "daily", KEEP_DAILY)
        weekly = _prune(work, "weekly", KEEP_WEEKLY)
        (work / "README.md").write_text(README)
        # one fresh orphan commit holding everything, force-pushed: history never grows
        ident = ["-c", "user.name=Catalyst backup", "-c", "user.email=catalyst@users.noreply.github.com"]
        git(work, "checkout", "-q", "--orphan", "snapshot")
        git(work, "add", "-A")
        cm = git(work, *ident, "commit", "-q", "-m", f"Catalyst backup {today} ({len(daily)} daily, {len(weekly)} weekly)")
        if cm.returncode != 0:
            raise RuntimeError(f"git commit failed ({_first(cm)})")
        p = git(work, "push", "-q", "--force", "origin", "snapshot:main")
        if p.returncode != 0:
            raise RuntimeError(f"push to github.com/{slug} failed ({_first(p)})")
        return daily, weekly


def keep_local(snapshot_dir, today):
    base = config.DATA_DIR / "backups" / "snapshots"
    dest = base / today
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(snapshot_dir, dest)
    return _prune(config.DATA_DIR / "backups", "snapshots", KEEP_DAILY)


def _save_status(ok, msg, size=None):
    try:
        import appstate
        appstate.update("backup.last", {"time": datetime.now(ET).isoformat(timespec="seconds"), "ok": ok,
                                        "message": msg[:400], "gz_bytes": size})
    except Exception as e:
        log(f"(could not save backup status: {e})")


def run(push=True):
    """Make one backup. Returns (ok, message). Sends an alert on failure. Never raises."""
    today = datetime.now(ET).strftime("%Y-%m-%d")
    t0 = time.monotonic()
    try:
        if not config.DB_PATH.exists():
            raise RuntimeError(f"no database at {config.DB_PATH}")
        with tempfile.TemporaryDirectory() as td:
            snap = Path(td) / today
            man = build_snapshot(snap)
            size = man["db_gz_bytes"]
            where = keep_local(snap, today)
            if push and repo_slug():
                daily, weekly = push_to_github(snap, today)
                msg = (f"Backed up to github.com/{repo_slug()}: database {man['db_raw_bytes'] / 1e6:.1f} MB -> "
                       f"{size / 1e6:.2f} MB gzipped; {len(daily)} daily and {len(weekly)} weekly copies kept")
            else:
                msg = (f"Saved on the data disk only ({'BACKUP_REPO not set' if not repo_slug() else 'push off'}): "
                       f"{size / 1e6:.2f} MB gzipped; {len(where)} copies kept in backups/snapshots/")
        msg += f" ({time.monotonic() - t0:.0f}s)"
        log(msg)
        _save_status(True, msg, size)
        return True, msg
    except Exception as e:
        msg = f"Backup failed: {e}"
        log(msg)
        _save_status(False, msg)
        try:
            import alerts
            alerts.send("backup_failed", msg)
        except Exception:
            pass
        return False, msg


# ---------------------------------------------------------------- token check
def check_token(alert=True):
    """Check the GitHub token(s) can reach the archive/backup repos and when they expire.
    Returns a list of text lines. GitHub reports a fine-grained token's expiry in a response header."""
    import requests
    out = []
    pairs = []
    arch = _env("ARCHIVE_SLUG")                     # owner/name, exported by start.sh
    if arch and re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", arch) and _env("ARCHIVE_TOKEN"):
        pairs.append(("archive", arch, _env("ARCHIVE_TOKEN")))
    if repo_slug() and token():
        pairs.append(("backup", repo_slug(), token()))
    for what, slug, tok in pairs:
        try:
            r = requests.get(f"https://api.github.com/repos/{slug}", timeout=20,
                             headers={"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json"})
        except Exception as e:
            out.append(f"{what}: could not reach GitHub ({e})")
            continue
        exp = r.headers.get("github-authentication-token-expiration", "")
        if r.status_code != 200:
            line = f"{what} repo {slug}: GitHub said HTTP {r.status_code}; the token may have expired or lost access"
            out.append(line)
            if alert:
                import alerts
                alerts.send("token_failed", line)
            continue
        line = f"{what} repo {slug}: token works" + (f", expires {exp}" if exp else ", no expiry reported")
        out.append(line)
        if exp:
            try:
                when = datetime.strptime(exp.replace(" UTC", "").strip()[:19], "%Y-%m-%d %H:%M:%S")
                days = (when - datetime.now(timezone.utc).replace(tzinfo=None)).days
                if days <= 14 and alert:
                    import alerts
                    alerts.send("token_expiring", f"Your GitHub token for {slug} expires in {days} day(s) ({exp}). "
                                                  "Make a new one (README: Renewing the GitHub tokens).")
            except ValueError:
                pass
    if not pairs:
        out.append("no GitHub repos/tokens configured")
    return out
