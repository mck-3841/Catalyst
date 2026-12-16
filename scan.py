"""ONE FULL SCAN. This is what the schedule runs twice a day (and the 'Run scan now' button).

  python scan.py                 normal scan (demo mode automatically if no API key in .env)
  python scan.py --demo          force demo mode (no AI calls, placeholder text, free)
  python scan.py --simulate-change   also fake one 'edited article' to test the What-changed feature
  python scan.py --briefing      also write today's briefing now, whatever the time

Steps: 1) read feeds & store new items  2) look for edited articles
       3) screen out low-value items, group repeat stories, AI impact analysis (in batches)
       4) group into stories & detect what changed  5) daily briefing (evening)
       6) archive to GitHub
"""
if __name__ == "__main__":         # on the server, run as the app user even from `fly ssh console`
    import runas
    runas.drop_to_app()

import argparse
import fcntl
import os
import json
import time
import sys
import traceback

import briefing
import budget
import config
import dedupe
import fetch
import health
import screen
import settings as S
import stories
import tickers as TICK
from db import connect, fmt_duration, now_iso
from llm import LLM

MAX_ATTEMPTS = 3              # an item whose analysis fails this many times is not retried (saves AI spend)
ALREADY_RUNNING = 75          # exit code when another scan holds the lock (not a failure)
ANALYSIS_COLS = ("summary", "key_finding", "industries", "global_economy", "market_sectors", "market_direction",
                 "market_magnitude", "market_horizon", "market_notes", "impact_score", "sector_tags", "tickers")


def _tickers_for(con, item_id, a):
    """Stocks/ETFs/commodities this article refers to (for the dashboard's price charts only)."""
    try:
        row = con.execute("SELECT title, substr(coalesce(content, feed_summary, ''), 1, 4000) FROM items WHERE id=?",
                          (item_id,)).fetchone()
        title, body = (row[0] or "", row[1] or "") if row else ("", "")
        primary = " ".join(str(a.get(k) or "") for k in ("summary", "market_sectors", "market_notes")) + " " + title
        found = TICK.detect(primary, body)
        return json.dumps(TICK.merge(a.get("tickers"), found))
    except Exception:                       # charts are a bonus: never let them break a scan
        return json.dumps(TICK.normalise(a.get("tickers")))


def save_analysis(con, item_id, a, llm, shared_from=None):
    """Store one analysis. If other items (repeats of the same story) share this item's
    analysis, they are updated too."""
    a = dict(a)
    if shared_from is None:
        a["tickers"] = _tickers_for(con, item_id, a)     # AI's list + obvious names found in the text
    elif not a.get("tickers"):
        a["tickers"] = "[]"
    vals = [a.get(c, "") for c in ANALYSIS_COLS]
    vals[ANALYSIS_COLS.index("impact_score")] = a.get("impact_score", 1)
    con.execute(
        f"""INSERT OR REPLACE INTO analyses (item_id, {', '.join(ANALYSIS_COLS)}, model, demo, created_at,
               shared_from) VALUES (?{',?' * len(ANALYSIS_COLS)},?,?,?,?)""",
        (item_id, *vals, "demo" if llm.demo else config.MODEL, int(llm.demo), now_iso(), shared_from))
    if shared_from is None:
        for (other,) in con.execute("SELECT item_id FROM analyses WHERE shared_from=?", (item_id,)).fetchall():
            save_analysis(con, other, a, llm, shared_from=item_id)
    con.commit()


def _length(item):
    return len((item["content"] or item["feed_summary"] or "")[: config.MAX_ARTICLE_CHARS])


def pending_backlog(con, exclude, limit):
    """Earlier items that never got an analysis (e.g. the AI failed last time)."""
    cutoff = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - config.MAX_AGE_DAYS_RESEARCH * 86400))
    rows = con.execute(
        """SELECT i.id FROM items i LEFT JOIN analyses a ON a.item_id = i.id
           WHERE a.item_id IS NULL AND coalesce(i.screened_out, 0) = 0 AND i.published >= ?
             AND coalesce(i.analysis_attempts, 0) < ?
           ORDER BY i.published DESC LIMIT ?""", (cutoff, MAX_ATTEMPTS, limit)).fetchall()
    ex = set(exclude)
    return [r[0] for r in rows if r[0] not in ex]


def analyse_items(con, ids, llm, errors):
    """AI analysis for the given (already screened) items. Repeat stories are analysed once and
    the result is shared. Short articles go to the AI in batches. Returns (analysed, ai_items)."""
    if not ids:
        return 0, 0
    q = ",".join("?" * len(ids))
    items = [dict(r) for r in con.execute(f"SELECT * FROM items WHERE id IN ({q})", ids)]
    groups = {}
    for it in items:
        groups.setdefault(it["dup_cluster"] or it["id"], []).append(it)

    to_run, share = [], []          # share = (item, from_item_id)
    for key, members in groups.items():
        # Already analysed elsewhere in this group (an earlier scan)? Reuse it.
        done = con.execute(
            """SELECT a.item_id FROM analyses a JOIN items i ON i.id = a.item_id
               WHERE coalesce(i.dup_cluster, i.id) = ? AND a.shared_from IS NULL ORDER BY a.item_id LIMIT 1""",
            (key,)).fetchone()
        if done and S.get("dedupe.enabled", True):
            share += [(m, done[0]) for m in members if m["id"] != done[0]]
            continue
        if not S.get("dedupe.enabled", True):
            to_run += members
            continue
        rep = max(members, key=lambda m: (m["content_source"] == "article", _length(m), -m["id"]))
        to_run.append(rep)
        share += [(m, rep["id"]) for m in members if m["id"] != rep["id"]]

    cfg = S.get("batch", {})
    size = max(1, min(10, int(cfg.get("size", 8)))) if cfg.get("enabled", True) else 1
    short = [it for it in to_run if _length(it) <= int(cfg.get("short_article_chars", 2500))] if size > 1 else []
    long_ = [it for it in to_run if it not in short]
    chunks = [short[i:i + size] for i in range(0, len(short), size)] + [[it] for it in long_]
    if short:
        print(f"   {len(short)} short items in {-(-len(short) // size)} batch call(s), "
              f"{len(long_)} longer items one by one")
    analysed, done_ids, n = 0, set(), 0
    for chunk in chunks:
        try:
            results = llm.analyze_batch(chunk, log=print)
        except Exception as e:
            results = {}
            errors.append(f"analysis batch: {e}")
        for it in chunk:
            n += 1
            a = results.get(it["id"])
            if a is None:
                con.execute("UPDATE items SET analysis_attempts = coalesce(analysis_attempts, 0) + 1 WHERE id=?",
                            (it["id"],))
                con.commit()
                errors.append(f"analysis {it['id']}: failed")
                print(f"   ! analysis failed for '{it['title'][:50]}'")
                continue
            save_analysis(con, it["id"], a, llm)
            done_ids.add(it["id"])
            analysed += 1
            print(f"   [{n}/{len(to_run)}] {it['source']}: {it['title'][:70]}")
    for it, src_id in share:
        row = con.execute("SELECT * FROM analyses WHERE item_id=?", (src_id,)).fetchone()
        if row is None:
            continue                     # the shared analysis failed; retried next scan
        save_analysis(con, it["id"], dict(row), llm, shared_from=src_id)
        analysed += 1
        print(f"   = {it['source']}: {it['title'][:60]} (repeat, shares analysis of item {src_id})")
    return analysed, len(done_ids)


def simulate_edit(con):
    """Demo helper: pretend the newest stored article was published with a different headline earlier."""
    row = con.execute("SELECT * FROM items ORDER BY published DESC LIMIT 1").fetchone()
    if not row:
        return []
    old_title = "(earlier wording, simulated) " + row["title"]
    con.execute("UPDATE items SET title=? WHERE id=?", (old_title, row["id"]))
    con.commit()
    return [{"item_id": row["id"], "old_title": old_title, "old_text": (row["content"] or "")[:1500],
             "new_title": row["title"], "new_text": row["content"] or "", "from_feed": False}]


def record_timing(con, started, total, fetch_sec, ai_sec, feeds, failed, fetched, analyzed, demo, extra="",
                  screened=0, repeats=0, llm=None):
    """Save how long this scan took, print a one-line summary, and add it to logs/scan_history.log.
    Never stops the scan if something goes wrong here."""
    line = (f"Scan finished in {fmt_duration(total)}: {feeds} feeds checked ({failed} failed), "
            f"{fetched} new items fetched, {analyzed} analyzed"
            f"{f' ({screened} skipped, {repeats} repeats)' if screened or repeats else ''} | "
            f"fetching {fmt_duration(fetch_sec)}, AI analysis {fmt_duration(ai_sec)}")
    if extra:
        line += f" | {extra}"
    print(line)
    try:
        con.execute(
            """INSERT INTO scan_runs (started_at, finished_at, duration_sec, fetch_sec, ai_sec, feeds_checked,
                   feeds_failed, items_fetched, items_analyzed, demo, items_screened, items_repeats, ai_calls,
                   prompt_tokens, completion_tokens) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (started, now_iso(), round(total, 1), round(fetch_sec, 1), round(ai_sec, 1), feeds, failed,
             fetched, analyzed, int(demo), screened, repeats, llm.calls if llm else None,
             llm.prompt_tokens if llm else None, llm.completion_tokens if llm else None))
        con.commit()
    except Exception as e:
        print(f"(could not save scan timing: {e})")
    try:
        config.LOG_DIR.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%d %H:%M")
        with open(config.LOG_DIR / "scan_history.log", "a", encoding="utf-8") as f:
            f.write(f"{stamp}  {line}{'  [demo]' if demo else ''}\n")
    except Exception as e:
        print(f"(could not write logs/scan_history.log: {e})")


def main(argv=None):
    ap = argparse.ArgumentParser(description="Scan feeds and analyse new articles.")
    ap.add_argument("--demo", action="store_true", help="no AI calls; placeholder analysis")
    ap.add_argument("--simulate-change", action="store_true", help="fake one edited article (testing)")
    ap.add_argument("--max", type=int, default=None, help="override MAX_NEW_ITEMS for this run")
    ap.add_argument("--briefing", action="store_true", help="write today's briefing now (any time of day)")
    args = ap.parse_args(argv)

    # Prevent two scans running at once (e.g. the schedule and the button). The operating system lock is
    # released automatically when this process ends for any reason, so it can never go stale.
    lock = config.DB_PATH.parent / "scan.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    with open(lock, "a+") as lf:
        try:
            fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("Another scan is already running. Try again in a few minutes.")
            return ALREADY_RUNNING
        lf.seek(0)
        lf.truncate()
        lf.write(str(os.getpid()))
        lf.flush()
        return _scan(args)


def _scan(args):
    con = connect()
    llm = LLM(demo=args.demo)
    ai_ok = llm.demo or budget.begin_scan()       # False when the AI spending cap is reached
    started = now_iso()
    t_start = time.monotonic()
    print(f"=== Scan started {started} ({'DEMO mode, no API key' if llm.demo else 'model ' + config.MODEL}) ===")
    errors = []

    print("1) Reading feeds...")
    feeds_checked = len(config.load_sources())
    new_ids, edits, feed_errors = fetch.collect(con, max_new=args.max)
    errors += feed_errors
    print(f"   {len(new_ids)} new items stored")
    try:                                   # Tax tab: type + key dates of new Federal Register documents (no AI)
        import taxmeta
        n_tax = taxmeta.update(con, log=print)
        if n_tax:
            print(f"   {n_tax} tax document detail(s) saved")
    except Exception as e:
        print(f"   (tax document details skipped: {e.__class__.__name__}: {e})")

    print("2) Checking recent articles for edits...")
    edits += fetch.recheck_pages(con)

    fetch_sec = time.monotonic() - t_start  # everything so far was downloading
    t_ai = time.monotonic()

    print(f"3) Screening and grouping {len(new_ids)} new items...")
    keep_ids = screen.screen_items(con, new_ids)
    screened = len(new_ids) - len(keep_ids)
    try:
        repeats = dedupe.assign_clusters(con, new_ids)
    except Exception as e:
        repeats = {}
        errors.append(f"repeat grouping: {e}")
        traceback.print_exc()
    n_repeats = sum(1 for i in keep_ids if i in repeats)
    backlog = pending_backlog(con, keep_ids, config.MAX_NEW_ITEMS)
    if backlog:
        print(f"   + {len(backlog)} earlier item(s) that were never analysed")
    print(f"   {screened} skipped by the screen, {len(repeats)} repeat(s) of a story from another outlet; "
          f"analysing {len(keep_ids) + len(backlog)}...")
    if ai_ok:
        analyzed, _ = analyse_items(con, keep_ids + backlog, llm, errors)
    else:
        analyzed = 0
        msg = ("AI spending cap reached: articles were saved but not analysed "
               "(they will be analysed once there is room under the cap; see Settings)")
        print("   " + msg)
        errors.append(msg)

    if args.simulate_change:
        edits += simulate_edit(con)

    updates = 0
    if not ai_ok:
        edits = []          # edited articles are found again by a later scan
    for ed in edits:
        try:
            ch = llm.compare_edit(ed["old_title"], ed["old_text"], ed["new_title"], ed["new_text"])
            fetch.apply_edit(con, ed)
            if ch.get("changed"):
                row = con.execute("SELECT story_id FROM items WHERE id=?", (ed["item_id"],)).fetchone()
                stories.record_update(con, row["story_id"] if row else None, ed["item_id"], ed["item_id"],
                                      "article edited", ch, llm.demo)
                updates += 1
                con.commit()          # don't hold a write open across the AI call (usage recording)
                item = dict(con.execute("SELECT * FROM items WHERE id=?", (ed["item_id"],)).fetchone())
                save_analysis(con, ed["item_id"], llm.analyze(item), llm)  # refresh the analysis
        except Exception as e:
            errors.append(f"edit check {ed['item_id']}: {e}")
            print(f"   ! edit check failed: {e}")
    con.commit()

    print("4) Grouping into stories and checking what changed...")
    try:
        if ai_ok:
            updates += stories.assign_stories(con, keep_ids, llm)
    except Exception as e:
        errors.append(f"stories: {e}")
        traceback.print_exc()
    ai_sec = time.monotonic() - t_ai  # AI analysis + edit/story checks (rough split)

    con.execute(
        """INSERT INTO runs (started_at, finished_at, new_items, analyzed, updates, prompt_tokens,
               completion_tokens, demo, errors) VALUES (?,?,?,?,?,?,?,?,?)""",
        (started, now_iso(), len(new_ids), analyzed, updates, llm.prompt_tokens, llm.completion_tokens,
         int(llm.demo), "\n".join(errors)))
    con.commit()

    print(f"5) Done: {len(new_ids)} new, {analyzed} analysed, {updates} story updates, "
          f"{llm.prompt_tokens:,} prompt + {llm.completion_tokens:,} completion tokens, {len(errors)} errors.")

    brief_ok = False
    try:
        if ai_ok:
            brief_ok = briefing.maybe_write(con, llm, force=args.briefing)
    except Exception as e:  # the briefing must never break a scan
        errors.append(f"briefing: {e}")
        print(f"   ! briefing failed: {e}")

    try:
        import predict
        predict.refresh_prices(con)
    except Exception as e:
        print(f"   (price update for the Prediction check skipped: {e})")

    try:                                   # Today page: upcoming data releases, Fed decisions, auctions, earnings
        import econcal
        econcal.refresh(con, log=print)
    except Exception as e:
        print(f"   (economic calendar skipped: {e.__class__.__name__}: {e})")

    try:
        bad = health.flagged(con)
        if bad:
            print(f"   Source health: {len(bad)} feed(s) need attention: " +
                  "; ".join(f"{b['source']} ({b['status']})" for b in bad[:8]))
    except Exception as e:
        print(f"   (source health check skipped: {e})")

    # Save every item as Markdown in the GitHub archive (only if ARCHIVE_REPO is set in .env).
    try:
        import archive
        archive_note = archive.run(con)
    except Exception as e:  # archiving must never break a scan
        archive_note = f"archive error ({e})"

    if brief_ok:
        archive_note = ("briefing written; " + archive_note) if archive_note else "briefing written"
    record_timing(con, started, time.monotonic() - t_start, fetch_sec, ai_sec, feeds_checked,
                  len(feed_errors), len(new_ids), analyzed, llm.demo, archive_note,
                  screened=screened, repeats=n_repeats, llm=llm)
    con.execute("UPDATE story_updates SET notified=1 WHERE notified=0")
    con.commit()
    return 0


if __name__ == "__main__":
    sys.exit(main())
