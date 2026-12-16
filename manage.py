"""Catalyst maintenance commands (one entry point for everything you'd run by hand).

On the server:  fly ssh console -C "python /app/manage.py <command>"
Locally:        python manage.py <command>

  backup [--no-push]                 make a backup now (the scheduler does this nightly)
  check-token                        check the GitHub tokens work and when they expire
  restore --list [--local]           list backup snapshots (GitHub, or --local = on the data disk)
  restore --snapshot daily/YYYY-MM-DD [--local] [--with-config]
  restore --file /data/news.db.gz    restore a database file you uploaded yourself
  reset-2fa [--sign-out-everyone]    turn admin two-step sign-in off (lost phone AND recovery codes)
  clear-lockouts                     end sign-in lockouts (wrong passwords and wrong 6-digit codes)
  find-feed URL [URL ...]            find a site's RSS/Atom feed
  check-feeds                        test every feed in sources.yaml

When started as root (fly ssh console), it re-runs itself as the 'app' user so files stay readable by the app.
"""
if __name__ == "__main__":         # on the server, run as the app user even from `fly ssh console`
    import runas
    runas.drop_to_app()


import argparse  # noqa: E402
import sys  # noqa: E402
import gzip  # noqa: E402
import shutil  # noqa: E402
import sqlite3  # noqa: E402
import tempfile  # noqa: E402
import time  # noqa: E402
from pathlib import Path  # noqa: E402

import config  # noqa: E402

RESTORE_CONFIG_FILES = {"settings.yaml": config.SETTINGS_FILE, "sources.yaml": config.SOURCES_FILE,
                        "admin_settings.json": config.DATA_DIR / "admin_settings.json",
                        "invites.json": config.DATA_DIR / "auth" / "invites.json"}


# ---------------------------------------------------------------- restore
def _clone_backups(td):
    import backup
    slug = backup.repo_slug()
    if not slug:
        sys.exit("BACKUP_REPO is not set. Use --file or --local instead.")
    p = backup.git(td, "clone", "-q", "--depth", "1", f"https://github.com/{slug}.git", "repo")
    repo = Path(td) / "repo"
    if p.returncode != 0 and not (repo / ".git").exists():
        sys.exit(f"Could not download github.com/{slug}: {backup._first(p)}")
    if backup.git(repo, "fetch", "-q", "--depth", "1", "origin", "main").returncode != 0:
        sys.exit(f"github.com/{slug} has no backups yet (no 'main' branch).")
    backup.git(repo, "checkout", "-q", "-f", "-B", "main", "FETCH_HEAD")
    return repo


def _snapshots(base):
    out = []
    for sub in ("daily", "weekly", "snapshots"):
        d = base / sub
        if d.exists():
            out += [f"{sub}/{p.name}" for p in sorted(d.iterdir(), reverse=True) if (p / "news.db.gz").exists()]
    return out


def restore_db(gz_path):
    """Check a news.db.gz, keep a copy of the current database, then swap the backup in."""
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td) / "news.db"
        with gzip.open(gz_path, "rb") as fi, open(tmp, "wb") as fo:
            shutil.copyfileobj(fi, fo)
        con = sqlite3.connect(tmp)
        ok = con.execute("PRAGMA integrity_check").fetchone()[0]
        n = con.execute("SELECT COUNT(*) FROM items").fetchone()[0]
        con.close()
        if ok != "ok":
            sys.exit(f"The backup failed its integrity check ({ok}). Nothing was changed.")
        dbp = config.DB_PATH
        dbp.parent.mkdir(parents=True, exist_ok=True)
        if dbp.exists():
            keep = dbp.parent / "backups" / f"news-before-restore-{time.strftime('%Y%m%d-%H%M%S')}.db"
            keep.parent.mkdir(parents=True, exist_ok=True)
            src, dst = sqlite3.connect(dbp), sqlite3.connect(keep)
            src.backup(dst)
            src.close()
            dst.close()
            print(f"Current database saved as {keep}")
        final_tmp = dbp.parent / ".news-restore.tmp"
        shutil.copyfile(tmp, final_tmp)
        for extra in ("-wal", "-shm"):
            Path(str(dbp) + extra).unlink(missing_ok=True)
        final_tmp.replace(dbp)
    import db
    db.connect().close()                     # rebuilds the search index and the price cache table
    print(f"Restored {n} articles.")


def cmd_restore(a):
    if a.file:
        restore_db(Path(a.file))
    else:
        with tempfile.TemporaryDirectory() as td:
            base = (config.DATA_DIR / "backups") if a.local else _clone_backups(td)
            snaps = _snapshots(base)
            if a.list or not a.snapshot:
                print("Snapshots (newest first):\n  " + ("\n  ".join(snaps) if snaps else "(none)"))
                return 0
            folder = (base / a.snapshot).resolve()
            if base.resolve() not in folder.parents or not (folder / "news.db.gz").exists():
                sys.exit(f"No snapshot {a.snapshot}. Run with --list to see them.")
            restore_db(folder / "news.db.gz")
            if a.with_config:
                for name, dest in RESTORE_CONFIG_FILES.items():
                    if (folder / name).exists():
                        Path(dest).parent.mkdir(parents=True, exist_ok=True)
                        if Path(dest).exists():
                            shutil.copy2(dest, str(dest) + ".before-restore")
                        shutil.copy2(folder / name, dest)
                        print(f"Restored {name}")
    print("Done. Now restart the app:  fly apps restart")
    return 0


# ---------------------------------------------------------------- other commands
def cmd_backup(a):
    import backup
    ok, _ = backup.run(push=not a.no_push)
    return 0 if ok else 1


def cmd_check_token(a):
    import backup
    print("\n".join(backup.check_token(alert=False)))
    return 0


def cmd_reset_2fa(a):
    import auth_store as A
    was = A.totp_enabled()
    A.reset_totp()
    if a.sign_out_everyone:
        print(f"Ended {A.end_all_sessions()} session(s).")
    A.log_event("2fa reset (command line)", True, role="admin", reason="manage.py reset-2fa")
    print("Two-step sign-in was " + ("on; it is now OFF." if was else "already off.")
          + " Admin sessions were signed out. Sign in with your password and set it up again on the Access page.")
    return 0


def cmd_clear_lockouts(a):
    import auth_store as A
    (config.DATA_DIR / "login_throttle.json").unlink(missing_ok=True)
    A.clear_totp_failures()
    A.log_event("lockouts cleared (command line)", True, role="admin", reason="manage.py clear-lockouts")
    print("Sign-in lockouts cleared.")
    return 0


def cmd_find_feed(a):
    from urllib.parse import urlparse
    import find_feed as F
    for site in a.urls:
        site = F.normalize_url(site)
        print(f"\nLooking for feeds on {site} ...")
        feeds = F.find_feeds(site)
        if not feeds:
            print("  No working feed found. The site may not offer one, or may block automated readers.")
            continue
        for f in feeds:
            print(f"  OK  {f['url']}\n      {f['items']} items, newest {f['newest']} | e.g. \"{f['sample']}\"")
        best = feeds[0]
        print(f"\n  sources.yaml entry:\n  - name: {best['title'] or urlparse(site).netloc}\n    category: Uncategorized"
              f"\n    type: news\n    feed_url: {best['url']}\n")
    return 0


def cmd_check_feeds(a):
    import find_feed as F
    F.check_all()
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="manage.py", description="Catalyst maintenance commands.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("backup", help="make a backup now")
    p.add_argument("--no-push", action="store_true", help="keep the snapshot on the data disk only")
    p.set_defaults(fn=cmd_backup)
    sub.add_parser("check-token", help="check the GitHub tokens").set_defaults(fn=cmd_check_token)
    p = sub.add_parser("restore", help="restore from a backup")
    p.add_argument("--list", action="store_true")
    p.add_argument("--local", action="store_true", help="use the snapshots on the data disk")
    p.add_argument("--snapshot", help="e.g. daily/2026-12-10")
    p.add_argument("--file", help="a news.db.gz file")
    p.add_argument("--with-config", action="store_true", help="also restore settings, sources, cap and invites")
    p.set_defaults(fn=cmd_restore)
    p = sub.add_parser("reset-2fa", help="turn admin two-step sign-in off")
    p.add_argument("--sign-out-everyone", action="store_true")
    p.set_defaults(fn=cmd_reset_2fa)
    sub.add_parser("clear-lockouts", help="end sign-in lockouts").set_defaults(fn=cmd_clear_lockouts)
    p = sub.add_parser("find-feed", help="find a site's RSS/Atom feed")
    p.add_argument("urls", nargs="+")
    p.set_defaults(fn=cmd_find_feed)
    sub.add_parser("check-feeds", help="test every feed in sources.yaml").set_defaults(fn=cmd_check_feeds)
    a = ap.parse_args(argv)
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
