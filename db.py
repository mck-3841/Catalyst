"""SQLite database: one file (data/news.db) holds every article, analysis and story update.

Upgrades are automatic: when a new version of the app needs new columns or tables, they are
added the first time the app or a scan opens the database. Before the first upgrade a backup
copy is saved in data/backups/. Nothing is ever deleted.
"""
import sqlite3
import time
from datetime import datetime, timezone

from config import DB_PATH

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guid TEXT UNIQUE,                 -- unique id from the feed (or the link)
    source TEXT, category TEXT, type TEXT,  -- type = 'news' or 'research'
    title TEXT, link TEXT,
    published TEXT,                   -- ISO time (UTC)
    fetched_at TEXT,
    feed_summary TEXT,
    content TEXT,                     -- article text (or feed summary if not free)
    content_source TEXT,              -- 'article' or 'feed summary'
    title_hash TEXT, content_hash TEXT, feed_hash TEXT,
    last_checked TEXT,
    story_id INTEGER,
    embedding TEXT,                   -- JSON list, only if EMBED_MODEL is set
    paywalled INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS item_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER, title TEXT, content TEXT, content_hash TEXT, seen_at TEXT
);
CREATE TABLE IF NOT EXISTS analyses (
    item_id INTEGER PRIMARY KEY,
    summary TEXT, key_finding TEXT,
    industries TEXT, global_economy TEXT,
    market_sectors TEXT, market_direction TEXT, market_magnitude TEXT,
    market_horizon TEXT, market_notes TEXT,
    impact_score INTEGER,
    model TEXT, demo INTEGER, created_at TEXT
);
CREATE TABLE IF NOT EXISTS stories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    label TEXT, created_at TEXT, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS story_updates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    story_id INTEGER, item_id INTEGER, prev_item_id INTEGER,
    kind TEXT,                        -- 'article edited' or 'follow-up'
    headline TEXT, what_changed TEXT, old_claim TEXT, new_claim TEXT,
    impact_changed INTEGER, impact_note TEXT,
    demo INTEGER, created_at TEXT, seen INTEGER DEFAULT 0, notified INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT, finished_at TEXT, new_items INTEGER, analyzed INTEGER,
    updates INTEGER, prompt_tokens INTEGER, completion_tokens INTEGER,
    demo INTEGER, errors TEXT
);
-- Scan timing (added later; created automatically on existing databases, nothing is lost)
CREATE TABLE IF NOT EXISTS scan_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT, finished_at TEXT,   -- ISO time (UTC)
    duration_sec REAL,                   -- total scan time
    fetch_sec REAL,                      -- time reading feeds/articles and re-checking for edits
    ai_sec REAL,                         -- time spent on AI analysis and story checks
    feeds_checked INTEGER, feeds_failed INTEGER,
    items_fetched INTEGER, items_analyzed INTEGER,
    demo INTEGER
);
CREATE INDEX IF NOT EXISTS idx_items_published ON items(published);
CREATE INDEX IF NOT EXISTS idx_items_story ON items(story_id);
CREATE INDEX IF NOT EXISTS idx_items_link ON items(link);
CREATE INDEX IF NOT EXISTS idx_items_source_title_hash ON items(source, title_hash);
-- Version 2 tables (added automatically to older databases, nothing is lost)
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS briefings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    day TEXT UNIQUE,                     -- local date, e.g. 2026-11-30
    markdown TEXT, item_ids TEXT,        -- item_ids = JSON list of the stories picked
    model TEXT, demo INTEGER, created_at TEXT
);
CREATE TABLE IF NOT EXISTS feed_health (
    source TEXT PRIMARY KEY, feed_url TEXT,
    first_checked TEXT, last_checked TEXT, last_ok TEXT, last_error TEXT,
    consecutive_failures INTEGER DEFAULT 0, total_failures INTEGER DEFAULT 0,
    entries_last INTEGER, newest_entry TEXT,   -- newest date listed in the feed
    last_new_item TEXT                          -- last time a NEW item was stored from it
);
CREATE TABLE IF NOT EXISTS prices (
    ticker TEXT, day TEXT, close REAL, PRIMARY KEY (ticker, day)
);
-- Tax sub-tab: details of Federal Register documents (type and key dates), saved once per document
CREATE TABLE IF NOT EXISTS tax_meta (
    doc_number TEXT PRIMARY KEY, link TEXT,
    doc_type TEXT,                      -- Federal Register type: Rule, Proposed Rule, Notice, Presidential Document
    effective_on TEXT, comments_close_on TEXT, publication_date TEXT,   -- YYYY-MM-DD, empty when none
    fetched_at TEXT, status TEXT        -- status: ok, or missing (the API has no such document)
);
-- Version 3: short-lived copy of the dashboard's 5-day price charts (display only, never archived)
CREATE TABLE IF NOT EXISTS quote_cache (
    symbol TEXT PRIMARY KEY, fetched_at REAL, status TEXT, data TEXT
);
"""

# Columns added in version 2: {table: {column: type}}
NEW_COLUMNS = {
    "items": {
        "screened_out": "INTEGER DEFAULT 0",   # 1 = skipped by the relevance screen (no AI)
        "screen_reason": "TEXT",
        "dup_cluster": "INTEGER",              # id of the first item of its repeat-story group
        "dup_score": "REAL",
        "analysis_attempts": "INTEGER DEFAULT 0",   # failed AI analyses; given up after scan.MAX_ATTEMPTS
    },
    "analyses": {
        "shared_from": "INTEGER",              # analysis copied from this item (repeat story)
        "sector_tags": "TEXT",                 # JSON list of stock market sectors
        "tickers": "TEXT",                     # JSON list of Yahoo symbols the article refers to (v3)
    },
    "scan_runs": {
        "items_screened": "INTEGER",
        "items_repeats": "INTEGER",
        "ai_calls": "INTEGER",
        "prompt_tokens": "INTEGER",
        "completion_tokens": "INTEGER",
    },
}
SCHEMA_VERSION = "3"
_migrated = set()
FTS_OK = None   # True if full-text search (SQLite FTS5) is available


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _tune(con):
    """Wait up to 30 s for another process's lock, and use WAL mode so readers (the website) never block
    writers (the scan) and vice versa. WAL is saved in the database file, so it only changes once.
    Never fails the connection: on a file system without WAL support SQLite just keeps the old mode."""
    try:
        con.execute("PRAGMA busy_timeout=30000")
        if str(con.execute("PRAGMA journal_mode").fetchone()[0]).lower() != "wal":
            con.execute("PRAGMA journal_mode=WAL").fetchone()
    except sqlite3.Error:
        pass


def connect():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    existed = DB_PATH.exists() and DB_PATH.stat().st_size > 0
    if existed and str(DB_PATH) not in _migrated:
        _backup_once()
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    _tune(con)
    con.executescript(SCHEMA)
    if str(DB_PATH) not in _migrated:
        migrate(con)
        _migrated.add(str(DB_PATH))
    return con


def _backup_once():
    """Copy the database to data/backups/ before it is upgraded for the first time."""
    try:
        con = sqlite3.connect(DB_PATH, timeout=30)
        try:
            row = con.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        except sqlite3.OperationalError:
            row = None
        if row and row[0] >= SCHEMA_VERSION:
            con.close()
            return
        dest = DB_PATH.parent / "backups" / f"news-before-v{SCHEMA_VERSION}-{time.strftime('%Y%m%d-%H%M%S')}.db"
        dest.parent.mkdir(parents=True, exist_ok=True)
        bk = sqlite3.connect(dest)
        con.backup(bk)                     # safe copy even if a scan is running
        bk.close()
        con.close()
        print(f"(database backup saved before upgrade: {dest})")
    except Exception as e:
        print(f"(could not back up the database before upgrading: {e})")


def migrate(con):
    """Bring an older database up to date. Safe to run any number of times."""
    global FTS_OK
    for table, cols in NEW_COLUMNS.items():
        have = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
        for col, typ in cols.items():
            if col not in have:
                try:
                    con.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
                except sqlite3.OperationalError as e:
                    if "duplicate column" not in str(e):
                        raise
    con.execute("CREATE INDEX IF NOT EXISTS idx_items_dup ON items(dup_cluster)")
    con.commit()
    FTS_OK = _setup_fts(con)
    done = con.execute("SELECT value FROM meta WHERE key='dup_backfill'").fetchone()
    if not done:
        _backfill_clusters(con)
        con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('dup_backfill', ?)", (now_iso(),))
    con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', ?)", (SCHEMA_VERSION,))
    con.commit()


def _setup_fts(con):
    """Full-text search index over every stored article. Falls back gracefully if this
    computer's SQLite doesn't include FTS5 (the dashboard then uses a slower plain search)."""
    try:
        con.execute("CREATE VIRTUAL TABLE IF NOT EXISTS items_fts USING fts5(title, body, source, "
                    "tokenize='porter unicode61')")
    except sqlite3.OperationalError:
        return False
    con.executescript("""
        CREATE TRIGGER IF NOT EXISTS items_fts_ins AFTER INSERT ON items BEGIN
            INSERT INTO items_fts(rowid, title, body, source)
            VALUES (new.id, new.title, coalesce(new.content, new.feed_summary, ''), new.source);
        END;
        CREATE TRIGGER IF NOT EXISTS items_fts_upd AFTER UPDATE OF title, content ON items BEGIN
            DELETE FROM items_fts WHERE rowid = old.id;
            INSERT INTO items_fts(rowid, title, body, source)
            VALUES (new.id, new.title, coalesce(new.content, new.feed_summary, ''), new.source);
        END;
        CREATE TRIGGER IF NOT EXISTS items_fts_del AFTER DELETE ON items BEGIN
            DELETE FROM items_fts WHERE rowid = old.id;
        END;""")
    n_fts = con.execute("SELECT COUNT(*) FROM items_fts").fetchone()[0]
    n_items = con.execute("SELECT COUNT(*) FROM items").fetchone()[0]
    if n_fts != n_items:                     # first run (or out of step): rebuild the index
        con.execute("DELETE FROM items_fts")
        con.execute("INSERT INTO items_fts(rowid, title, body, source) "
                    "SELECT id, title, coalesce(content, feed_summary, ''), source FROM items")
    con.commit()
    return True


def _backfill_clusters(con):
    """One time only: group repeat stories among the articles already in the database, so the
    dashboard can show them as one card. Existing analyses are kept as they are."""
    try:
        import dedupe
        rows = [dict(r) for r in con.execute(
            "SELECT id, title, feed_summary, source, published FROM items ORDER BY published, id")]
        if not rows:
            return
        keys, scores = dedupe.cluster_rows(rows)
        for i, r in enumerate(rows):
            k = keys[i]
            lead = rows[k[1]]["id"] if isinstance(k, tuple) else k
            con.execute("UPDATE items SET dup_cluster=?, dup_score=? WHERE id=?", (lead, round(scores[i], 3), r["id"]))
        con.commit()
    except Exception as e:  # never block the app; items simply stay ungrouped
        print(f"(could not group earlier repeat stories: {e})")
        con.execute("UPDATE items SET dup_cluster=id WHERE dup_cluster IS NULL")


def fmt_duration(seconds):
    """65.2 -> '1m 5s'; 7 -> '7s'; 3725 -> '1h 2m 5s'."""
    seconds = int(round(seconds or 0))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m}m {s}s"
    if m:
        return f"{m}m {s}s"
    return f"{s}s"
