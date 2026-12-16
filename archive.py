"""Saves every article / research item as a Markdown file in a git repository (e.g. a private
GitHub repo), then commits and pushes. scan.py runs this automatically after every scan.

Run it by hand (first-time back-fill, or to retry a push that failed):
    python archive.py
    python archive.py --no-push      (write + commit, but don't push)

Settings: on the server start.sh clones ARCHIVE_REPO (owner/name) into /data/news-archive; locally,
ARCHIVE_REPO can be a folder path. ARCHIVE_PUSH=false commits without pushing.
Files are (re)written while an item can still change (REFRESH_DAYS after publication); older ones are left alone.

Each item becomes  <repo>/<Sector>/<YYYY>/<Month>/YYYY-MM-DD-short-title.md
(e.g. Energy/2026/November/2026-11-23-eia-raises-gas-forecast.md). The year comes from the publish
date, so 2027 items go in a 2027 folder automatically. Archives made with the older
<Sector>/<Month YYYY>/ layout are reorganised automatically (with git mv, history kept) on the next run.
Each file contains the article's details and its full text. The sector is the item's category from sources.yaml.

The ORIGINAL headline and text are never altered. If the publisher later edits the article, a
dated entry is added to a "## Changes" section near the top of the file (headline before/after,
sentences added/removed, and the AI's "what changed" note if there is one), newest first.
Repeat stories (the same event from other outlets) are listed in the front matter under
related_sources. Daily briefings are saved in Briefings/<YYYY>/<Month>/YYYY-MM-DD-briefing.md.
Nothing that goes wrong here ever stops a scan.
"""
if __name__ == "__main__":         # on the server, run as the app user even from `fly ssh console`
    import runas
    runas.drop_to_app()

import argparse
import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin

import yaml

import config
from db import connect

TABLE = """CREATE TABLE IF NOT EXISTS archived (
    item_id INTEGER PRIMARY KEY,
    path TEXT,            -- file path inside the repo (kept even if the headline changes)
    file_hash TEXT,       -- fingerprint of what was written; a change means 'rewrite the file'
    archived_at TEXT, updated_at TEXT
)"""

# Columns added for the "## Changes" feature. Added automatically to older databases.
EXTRA_COLUMNS = {
    "orig_title": "TEXT",          # headline exactly as first archived (never changed)
    "orig_body": "TEXT",           # text exactly as first archived (never changed)
    "orig_kind": "TEXT",           # 'article', 'feed summary' or 'none'
    "last_title": "TEXT",          # headline as last seen, to detect the NEXT change
    "last_hash": "TEXT",           # fingerprint of the text as last seen
    "last_body": "TEXT",           # text as last seen (to work out what was added/removed)
    "changes": "TEXT",             # JSON list of change entries, newest first
    "last_note_id": "INTEGER",     # newest AI 'what changed' note already used
    "legacy_symbols": "INTEGER",   # 1 = file archived before the Catalyst redesign: keep its ➕/➖ lines
}


def ensure_table(con):
    con.execute(TABLE)
    have = {r[1] for r in con.execute("PRAGMA table_info(archived)")}
    for col, typ in EXTRA_COLUMNS.items():
        if col not in have:
            con.execute(f"ALTER TABLE archived ADD COLUMN {col} {typ}")
    con.commit()


def settings():
    repo = config._get("ARCHIVE_REPO")
    push = config._get("ARCHIVE_PUSH", "true").lower() in ("1", "true", "yes", "on")
    return (Path(os.path.expanduser(repo)).resolve() if repo else None), push


def log(line):
    """Print one line and add it to logs/scan_history.log."""
    print(line)
    try:
        config.LOG_DIR.mkdir(parents=True, exist_ok=True)
        with open(config.LOG_DIR / "scan_history.log", "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M')}  {line}\n")
    except Exception:
        pass


def slugify(text, limit=60):
    s = re.sub(r"[^a-z0-9]+", "-", (text or "item").lower()).strip("-")
    return (s[:limit].rstrip("-")) or "item"


def folder_name(text):
    """Make a category safe as a folder name: '/' and ':' become '-', '&' becomes 'and'."""
    s = (text or "Uncategorized").replace("&", "and")
    s = re.sub(r'[/\\:*?"<>|]+', "-", s)
    s = re.sub(r"\s+", " ", s).strip(" .-")
    return s[:80] or "Uncategorized"


def _when(row):
    """Publish date (falls back to scan date) as a local datetime."""
    for ts in (row["published"], row["fetched_at"]):
        try:
            return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).astimezone()
        except (TypeError, ValueError):
            continue
    return datetime.now().astimezone()


_SOURCE_FEEDS = None


def _full_url(row):
    """Older items may have a link like '/news/x'; make it a full web address."""
    global _SOURCE_FEEDS
    link = row["link"] or ""
    if link.startswith("http"):
        return link
    if _SOURCE_FEEDS is None:
        try:
            _SOURCE_FEEDS = {s["name"]: s["feed_url"] for s in config.load_sources(include_disabled=True)}
        except Exception:
            _SOURCE_FEEDS = {}
    base = _SOURCE_FEEDS.get(row["source"])
    return urljoin(base, link) if base else link


def _fix_garbled(text):
    """Repair text saved by older versions with the wrong encoding (e.g. 'Ã©' -> 'é').
    Only fixes sequences that decode cleanly; anything else is left exactly as it was."""
    if not text or not any(c in text for c in ("â", "Ã", "Â")):
        return text

    def fix(m):
        try:
            return m.group(0).encode("latin-1").decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            return m.group(0)
    return re.sub(r"[\xc2-\xf4][\x80-\xbf]+", fix, text)


def _hash(text):
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:16]


def _body_of(row):
    """(text, kind) for an item as currently stored in the database."""
    body = _fix_garbled((row["content"] or "").strip())
    if not body:
        return "", "none"
    return body, ("article" if row["content_source"] == "article" else "feed summary")


def _local(ts):
    try:
        dt = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).astimezone()
        return f"{dt.strftime('%B')} {dt.day}, {dt.year} at {dt.strftime('%I:%M %p').lstrip('0')}"
    except (TypeError, ValueError):
        return ts or "unknown date"


def _sentences(text):
    parts = re.split(r"(?<=[.!?])\s+|\n+", text or "")
    return [p.strip() for p in parts if p.strip()]


def _trim(text, limit=300):
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def text_diff(old, new, max_items=8):
    """Sentences added and removed between two versions of the text."""
    a, b = _sentences(old), _sentences(new)
    added, removed = [], []
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if op in ("delete", "replace"):
            removed += a[i1:i2]
        if op in ("insert", "replace"):
            added += b[j1:j2]
    return {"added": [_trim(x) for x in added[:max_items]], "added_more": max(0, len(added) - max_items),
            "removed": [_trim(x) for x in removed[:max_items]], "removed_more": max(0, len(removed) - max_items)}


def render(row, arc, related=None, legacy_symbols=False):
    """The Markdown file: front matter, URL/date/source, the Changes section (if any), then the
    ORIGINAL text exactly as first archived. `related` = other outlets' articles on the same
    event (repeat stories), listed in the front matter only."""
    url, when = _full_url(row), _when(row)
    title = arc["orig_title"]
    meta = {
        "title": title,
        "source": row["source"],
        "category": row["category"],
        "type": row["type"],
        "url": url,
        "published": row["published"],
        "scanned": row["fetched_at"],
    }
    if related:
        meta["related_sources"] = related
    changes = json.loads(arc["changes"] or "[]")
    if changes:
        meta["changes"] = len(changes)
        meta["last_changed"] = changes[0]["detected"]
    front = yaml.safe_dump(meta, sort_keys=False, allow_unicode=True, width=1000).strip()
    parts = [f"---\n{front}\n---\n",
             f"# {title}\n",
             f"**Original URL:** <{url}>  \n**Published:** {when.strftime('%B')} {when.day}, {when.year}  \n"
             f"**Source:** {row['source']} · {row['category']} · {row['type']}\n"]
    if changes:
        parts.append(render_changes(changes, legacy_symbols))
    body, kind = arc["orig_body"] or "", arc["orig_kind"]
    if kind == "article" and body:
        parts.append("## Full text\n\n" + body + "\n")
    elif body:
        parts.append("> The full article text could not be extracted (it may be paywalled or blocked). "
                     "Below is the summary from the feed. Read the full article at the Original URL above.\n\n"
                     "## Feed summary\n\n" + body + "\n")
    else:
        parts.append("> No text could be extracted for this item. Read it at the Original URL above.\n")
    return "\n".join(parts)


def render_changes(changes, legacy_symbols=False):
    # Files archived before the Catalyst redesign keep their old ➕/➖ lines so they are not rewritten;
    # files archived from now on use plain words only.
    PLUS = "➕ " if legacy_symbols else ""
    MINUS = "➖ " if legacy_symbols else ""
    out = ["## Changes\n",
           "_The original headline and text below are kept exactly as first archived. "
           "Later edits by the publisher are listed here, newest first._\n"]
    for c in changes:
        head = f"### Change detected {_local(c['detected'])}"
        if c.get("updated"):
            head += f" (publisher's update time: {_local(c['updated'])})"
        out.append(head + "\n")
        lines = []
        if c.get("title_before") is not None:
            lines.append(f"- **Headline changed**  \n  Before: {c['title_before']}  \n  After: {c['title_after']}")
        if c.get("text"):
            t = c["text"]
            n_add, n_rem = len(t["added"]) + t["added_more"], len(t["removed"]) + t["removed_more"]
            if n_add or n_rem:
                lines.append(f"- **Text changed:** {n_add} sentence(s) added, {n_rem} removed")
                lines += [f"  - {PLUS}Added: \"{x}\"" for x in t["added"]]
                if t["added_more"]:
                    lines.append(f"  - {PLUS}…and {t['added_more']} more added")
                lines += [f"  - {MINUS}Removed: \"{x}\"" for x in t["removed"]]
                if t["removed_more"]:
                    lines.append(f"  - {MINUS}…and {t['removed_more']} more removed")
            else:
                lines.append("- **Text changed** (wording/formatting only)")
        for n in c.get("notes", []):
            note = f"- **AI note:** {n['what_changed']}"
            if n.get("old_claim") or n.get("new_claim"):
                note += f"  \n  Before: {n.get('old_claim', '')}  \n  Now: {n.get('new_claim', '')}"
            lines.append(note)
        out.append("\n".join(lines) + "\n")
    return "\n".join(out)


def _legacy_original(path, row):
    """For items archived by the earlier version (before the Changes feature): read the headline
    and text back from the existing file so the archived original stays exactly as it was."""
    try:
        text = path.read_text(encoding="utf-8")
        fm = yaml.safe_load(text.split("---\n", 2)[1]) or {}
        for marker, kind in (("## Full text\n\n", "article"), ("## Feed summary\n\n", "feed summary")):
            if marker in text:
                return fm.get("title") or row["title"], text.split(marker, 1)[1].rstrip("\n"), kind
        if "No text could be extracted" in text:
            return fm.get("title") or row["title"], "", "none"
    except Exception:
        pass
    body, kind = _body_of(row)
    return row["title"], body, kind


def _new_notes(con, item_id, after_id):
    """AI 'what changed' notes for this item's own edits (no impact analysis)."""
    rows = con.execute(
        """SELECT id, what_changed, old_claim, new_claim, created_at FROM story_updates
           WHERE item_id=? AND kind='article edited' AND id>? ORDER BY id""", (item_id, after_id or 0)).fetchall()
    return [dict(r) for r in rows]


def _identity(repo):
    """If git doesn't know your name/email yet, use a neutral one so commits still work."""
    if git(repo, "config", "user.email").stdout.strip():
        return []
    return ["-c", "user.name=Catalyst", "-c", "user.email=catalyst@users.noreply.github.com"]


def git(repo, *args, timeout=120):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0",                # never sit waiting for a password
               GIT_SSH_COMMAND="ssh -o BatchMode=yes -o ConnectTimeout=20")
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                          timeout=timeout, env=env)


def _first_line(proc):
    lines = [l.strip() for l in (proc.stderr or proc.stdout or "").splitlines() if l.strip()]
    key = [l for l in lines if l.lower().startswith(("fatal:", "error:", "remote:", "!"))]
    text = " ".join((key or lines)[:2])
    return text[:200] if text else f"exit code {proc.returncode}"


def write_files(con, repo):
    """Write new items, record changes to archived ones, and move files whose folder should change.
    Returns (new_count, updated_count)."""
    ensure_table(con)
    # Only items that can still change: never archived, adopted from the old version, or recent enough to get
    # edits, analyses or related-story links. Older files are left as they are, so a scan's archive step
    # stays the same size however big the archive grows.
    since = (datetime.now(timezone.utc) - timedelta(days=REFRESH_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = con.execute(
        """SELECT i.*, a.item_id AS a_id, a.path AS a_path, a.file_hash AS a_hash FROM items i
           LEFT JOIN archived a ON a.item_id = i.id
           WHERE a.item_id IS NULL OR a.orig_title IS NULL OR i.fetched_at >= ? OR i.published >= ?
           ORDER BY i.published, i.id""", (since, since)).fetchall()
    taken = {p for (p,) in con.execute("SELECT path FROM archived WHERE path IS NOT NULL")}
    related = _related_map(con)
    new = updated = 0
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for r in rows:
        when = _when(r)
        folder = f"{folder_name(r['category'])}/{when.year}/{when.strftime('%B')}"   # e.g. "Energy/2026/November"
        old_rel = r["a_path"]
        body_now, kind_now = _body_of(r)

        if old_rel:
            arc = dict(con.execute("SELECT * FROM archived WHERE item_id=?", (r["id"],)).fetchone())
            if arc["orig_title"] is None:              # archived by the earlier version: adopt its file
                t, b, k = _legacy_original(repo / old_rel, r)
                arc.update(orig_title=t, orig_body=b, orig_kind=k, last_title=t, last_body=b,
                           last_hash=_hash(b), changes="[]", last_note_id=None)
                if (repo / old_rel).exists():
                    # anything the old version already notes as an edit counts as seen
                    arc["last_note_id"] = (con.execute(
                        "SELECT MAX(id) FROM story_updates WHERE item_id=? AND kind='article edited'",
                        (r["id"],)).fetchone()[0])
            rel = f"{folder}/{Path(old_rel).name}"    # keep the original file name
        else:
            arc = {"orig_title": r["title"], "orig_body": body_now, "orig_kind": kind_now,
                   "last_title": r["title"], "last_body": body_now, "last_hash": _hash(body_now),
                   "changes": "[]", "last_note_id": None}
            arc["last_note_id"] = con.execute(       # notes from before archiving aren't 'changes'
                "SELECT MAX(id) FROM story_updates WHERE item_id=? AND kind='article edited'",
                (r["id"],)).fetchone()[0]
            base = f"{folder}/{when.strftime('%Y-%m-%d')}-{slugify(r['title'])}"
            rel = base + ".md"
            if rel in taken or (repo / rel).exists():
                rel = f"{base}-{r['id']}.md"           # two items with the same headline on one day

        # --- detect a change since the last version we recorded (never the same change twice) ---
        title_changed = (r["title"] or "").strip() != (arc["last_title"] or "").strip()
        text_changed = bool(body_now) and _hash(body_now) != arc["last_hash"]
        notes = _new_notes(con, r["id"], arc["last_note_id"]) if old_rel else []
        if old_rel and (title_changed or text_changed):
            entry = {"detected": now}
            if title_changed:
                entry["title_before"], entry["title_after"] = arc["last_title"], r["title"]
            if text_changed:
                entry["text"] = text_diff(arc["last_body"] or "", body_now)
            if notes:
                entry["notes"] = [{k: n[k] for k in ("what_changed", "old_claim", "new_claim")} for n in notes]
            arc["changes"] = json.dumps([entry] + json.loads(arc["changes"] or "[]"))
            arc["last_title"] = r["title"]
            if text_changed:
                arc["last_body"], arc["last_hash"] = body_now, _hash(body_now)
        if notes:
            arc["last_note_id"] = notes[-1]["id"]      # each AI note is used at most once

        moved = bool(old_rel) and rel != old_rel
        if moved and (rel in taken or (repo / rel).exists()):
            rel = f"{folder}/{Path(old_rel).stem}-{r['id']}.md"
        legacy_sym = _legacy_symbols(con, r["id"], bool(old_rel))
        text = render(r, arc, related.get(r["id"]), legacy_sym)
        h = _hash(text)
        if old_rel and not moved and r["a_hash"] == h and (repo / rel).exists():
            arc["legacy_symbols"] = int(legacy_sym)
            _save(con, r["id"], arc, rel, h, now, insert=False, touch=False)
            continue                                   # unchanged and in the right place
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        if moved:                                      # remove the old copy so there are no duplicates
            old_path = repo / old_rel
            if old_path.exists():
                old_path.unlink()
            _prune_empty_dirs(repo, old_path.parent)
            taken.discard(old_rel)
        taken.add(rel)
        if old_rel:
            updated += 1
        else:
            new += 1
        arc["legacy_symbols"] = int(legacy_sym)
        _save(con, r["id"], arc, rel, h, now, insert=not old_rel, touch=True)
    con.commit()
    return new, updated


def _related_map(con):
    """{item_id: [{source, url}, ...]} for items that are repeats of the same story."""
    out = {}
    try:
        groups = {}
        for r in con.execute("""SELECT id, source, link, published, fetched_at, dup_cluster FROM items
                                WHERE dup_cluster IN (SELECT dup_cluster FROM items WHERE dup_cluster IS NOT NULL
                                GROUP BY dup_cluster HAVING COUNT(*) > 1) ORDER BY published, id"""):
            groups.setdefault(r["dup_cluster"], []).append(r)
        for members in groups.values():
            for m in members:
                out[m["id"]] = [{"source": o["source"], "url": _full_url(o)} for o in members if o["id"] != m["id"]]
    except Exception:
        pass                        # older database without repeat grouping: nothing to add
    return out


MONTHS = ("January February March April May June July August September October November December").split()
OLD_MONTH_DIR = re.compile(r"^(%s) (\d{4})$" % "|".join(MONTHS))


def _new_rel(old_rel):
    """'Energy/November 2026/x.md' -> 'Energy/2026/November/x.md' (None if not old-style)."""
    parts = Path(old_rel).parts
    if len(parts) == 3:
        m = OLD_MONTH_DIR.match(parts[1])
        if m:
            return f"{parts[0]}/{m.group(2)}/{m.group(1)}/{parts[2]}"
    return None


REFRESH_DAYS = 21          # archived files are kept up to date for this long after publication


def migrate_layout(con, repo):
    """One-time reorganisation from <Sector>/<Month YYYY>/ to <Sector>/<YYYY>/<Month>/ (briefings too).
    Files are moved with 'git mv' so their history is kept; contents are never changed. Safe to run
    any number of times, and it picks up where it left off if it was interrupted.
    Returns the number of files moved (0 when there's nothing left to do)."""
    ensure_table(con)
    moved = 0
    tracked = set(git(repo, "ls-files", "-z").stdout.split("\0"))
    for top in sorted(p for p in repo.iterdir() if p.is_dir() and not p.name.startswith(".")):
        for month_dir in sorted(p for p in top.iterdir() if p.is_dir() and OLD_MONTH_DIR.match(p.name)):
            for f in sorted(month_dir.rglob("*")):
                if not f.is_file():
                    continue
                old_rel = f.relative_to(repo).as_posix()
                new_rel = _new_rel(old_rel) if f.parent == month_dir else None
                if new_rel is None:              # something unexpected deeper down: leave it alone
                    continue
                dest = repo / new_rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                if dest.exists():
                    # an earlier interrupted run already put a copy there
                    if dest.read_bytes() == f.read_bytes():
                        if old_rel in tracked:
                            git(repo, "rm", "-q", "--cached", "--", old_rel)
                            git(repo, "add", "--", new_rel)     # so git records it as a rename
                        f.unlink()
                        moved += 1
                    continue                     # different content: keep both, never overwrite
                if old_rel in tracked:
                    r = git(repo, "mv", "--", old_rel, new_rel)
                    if r.returncode != 0:
                        raise RuntimeError(f"git mv failed for {old_rel}: {_first_line(r)}")
                else:
                    f.rename(dest)               # never committed yet: a plain move is enough
                moved += 1
            _prune_empty_dirs(repo, month_dir)
    # Point the database at the new places (also fixes rows left over from an interrupted run).
    for item_id, path in con.execute("SELECT item_id, path FROM archived").fetchall():
        new_rel = _new_rel(path or "")
        if new_rel and (repo / new_rel).exists() and not (repo / path).exists():
            con.execute("UPDATE archived SET path=? WHERE item_id=?", (new_rel, item_id))
    con.commit()
    if git(repo, "diff", "--cached", "--quiet").returncode != 0:
        staged = git(repo, "diff", "--cached", "-M", "--name-status").stdout.splitlines()
        moved = sum(1 for l in staged if l.startswith("R")) or moved   # includes moves from an interrupted run
        msg = (f"Reorganize archive into <Sector>/<Year>/<Month> folders "
               f"(e.g. Energy/2026/November; {moved} files moved, contents unchanged)")
        c = git(repo, *_identity(repo), "commit", "-q", "-m", msg)
        if c.returncode != 0:
            raise RuntimeError(f"git commit failed: {_first_line(c)}")
        log(f"Archive: moved {moved} files to the new <Sector>/<Year>/<Month> layout (committed; pushed with this scan)")
    return moved


def write_briefings(con, repo):
    """Daily briefings go in Briefings/<YYYY>/<Month>/YYYY-MM-DD-briefing.md. Returns files written."""
    import settings as S
    if not S.get("briefing.save_to_archive", True):
        return 0
    try:
        rows = con.execute("SELECT day, markdown FROM briefings ORDER BY day").fetchall()
    except Exception:
        return 0
    n = 0
    for r in rows:
        d = datetime.strptime(r["day"], "%Y-%m-%d")
        path = repo / "Briefings" / str(d.year) / d.strftime("%B") / f"{r['day']}-briefing.md"
        if path.exists() and path.read_text(encoding="utf-8") == r["markdown"]:
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(r["markdown"], encoding="utf-8")
        n += 1
    return n


def _legacy_symbols(con, item_id, existed):
    """True if this item's archive file was created before the Catalyst redesign (keep its ➕/➖).
    Decided once per item and stored in archived.legacy_symbols: items already in the archived
    table when this version first runs are 'before'; items archived afterwards are 'new'."""
    row = con.execute("SELECT legacy_symbols FROM archived WHERE item_id=?", (item_id,)).fetchone()
    if row is not None and row[0] is not None:
        return bool(row[0])
    flag = 1 if existed else 0
    if row is not None:
        con.execute("UPDATE archived SET legacy_symbols=? WHERE item_id=?", (flag, item_id))
    return bool(flag)


def _save(con, item_id, arc, rel, h, now, insert, touch):
    cols = ("orig_title", "orig_body", "orig_kind", "last_title", "last_hash", "last_body", "changes",
            "last_note_id", "legacy_symbols")
    vals = [arc.get(c) for c in cols]
    if insert:
        con.execute(f"INSERT INTO archived (item_id, path, file_hash, archived_at, updated_at, {', '.join(cols)}) "
                    f"VALUES (?,?,?,?,?{',?' * len(cols)})", (item_id, rel, h, now, now, *vals))
    else:
        sets = ", ".join(f"{c}=?" for c in cols)
        extra = ", path=?, file_hash=?, updated_at=?" if touch else ""
        params = vals + ([rel, h, now] if touch else [])
        con.execute(f"UPDATE archived SET {sets}{extra} WHERE item_id=?", (*params, item_id))


def _prune_empty_dirs(repo, d):
    try:
        while d != repo and repo in d.parents and d.is_dir() and not any(d.iterdir()):
            d.rmdir()
            d = d.parent
    except OSError:
        pass


def commit_and_push(repo, new, updated, push, briefs=0):
    """Returns a short status text. Never raises."""
    if shutil.which("git") is None:
        return "files saved, but git is not installed , so nothing was committed"
    if git(repo, "status", "--porcelain").stdout.strip():
        git(repo, "add", "-A")
        msg = f"Scan {time.strftime('%Y-%m-%d %H:%M')}: {new} new, {updated} updated"
        if briefs:
            msg += f", {briefs} briefing"
        c = git(repo, *_identity(repo), "commit", "-q", "-m", msg)
        if c.returncode != 0:
            return f"files saved, but git commit failed ({_first_line(c)})"
        status = f"committed \"{msg}\""
    else:
        status = "nothing new to commit"
    if not push:
        return status + "; push is off (ARCHIVE_PUSH=false)"
    if not git(repo, "remote").stdout.strip():
        return status + "; no GitHub remote set up, so nothing was pushed"
    try:
        p = git(repo, "push", "-q", "-u", "origin", "HEAD")
        if p.returncode != 0 and ("rejected" in p.stderr or "fetch first" in p.stderr):
            # Someone changed the repo on github.com: bring those changes in, then try once more.
            branch = git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() or "main"
            pull = git(repo, *_identity(repo), "pull", "-q", "--rebase", "origin", branch)
            if pull.returncode != 0:
                git(repo, "rebase", "--abort")      # leave the folder tidy; try again next scan
                return status + f"; PUSH FAILED: GitHub has changes that couldn't be merged ({_first_line(pull)})"
            p = git(repo, "push", "-q", "-u", "origin", "HEAD")
    except subprocess.TimeoutExpired:
        return status + "; push timed out (will retry next scan)"
    if p.returncode != 0:
        why = _first_line(p)
        if any(k in why for k in ("Username", "Authentication", "Permission denied", "403", "credential")):
            why += " -> the GitHub token was refused: check ARCHIVE_TOKEN (fly secrets set ARCHIVE_TOKEN=...)"
        return status + f"; PUSH FAILED, will retry next scan ({why})"
    return status + "; pushed"


def run(con=None, push=None):
    """Called by scan.py. Returns a short note for the scan summary ('' if archiving is off)."""
    repo, push_setting = settings()
    if repo is None:
        return ""                                      # archiving not configured: skip silently
    push = push_setting if push is None else push
    try:
        if not repo.is_dir() or not (repo / ".git").exists():
            log(f"Archive: {repo} is not a git repository yet (check ARCHIVE_REPO and ARCHIVE_TOKEN). "
                f"Nothing written; all items will be archived once it exists.")
            return "archive skipped (repo folder missing)"
        con = con or connect()
        if not con.execute("SELECT 1 FROM meta WHERE key='archive_layout_done'").fetchone():
            if migrate_layout(con, repo) == 0:              # nothing left to move: never walk the repo again
                con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('archive_layout_done', '1')")
                con.commit()
        new, updated = write_files(con, repo)
        briefs = write_briefings(con, repo)
        status = commit_and_push(repo, new, updated, push, briefs)
        extra = f", {briefs} briefing(s)" if briefs else ""
        log(f"Archive: {new} new, {updated} updated files{extra} in {repo} | {status}")
        if "FAILED" in status or "timed out" in status:
            _alert(f"The GitHub archive could not be pushed: {status}")
        return f"archived {new} new, {updated} updated{extra}"
    except Exception as e:  # never let archiving break a scan
        log(f"Archive: problem ({e}); files written so far are kept and will be committed next time")
        _alert(f"The archive step had a problem: {e}")
        return "archive error (see log)"


def _alert(detail):
    try:
        import alerts
        alerts.send("archive_failed", detail + "\nIf the GitHub token expired, make a new one and run: "
                                               "fly secrets set ARCHIVE_TOKEN=...")
    except Exception as e:
        print(f"(could not send the archive alert: {e})")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Archive all items as Markdown files in a git repo.")
    ap.add_argument("--no-push", action="store_true", help="commit locally but don't push")
    args = ap.parse_args()
    if settings()[0] is None:
        print("ARCHIVE_REPO is not set, so archiving is off.")
        sys.exit(0)
    note = run(push=False if args.no_push else None)
    sys.exit(0)
