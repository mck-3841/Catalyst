"""Step 1 of a scan: download the feeds, find NEW articles, and notice EDITED ones.

Run on its own (without AI analysis) with:   python fetch.py
"""
if __name__ == "__main__":         # on the server, run as the app user even from `fly ssh console`
    import runas
    runas.drop_to_app()

import calendar
import difflib
import hashlib
import html
import re
import time
from datetime import datetime, timedelta, timezone

import feedparser
from urllib.parse import urljoin, urlparse
from concurrent.futures import ThreadPoolExecutor

import apisources
import config
import netsafe
from db import connect, now_iso

HEADERS = {"User-Agent": config.USER_AGENT}


def _hash(text):
    return hashlib.sha256(_norm(text).encode("utf-8")).hexdigest()[:16]


def _norm(text):
    return re.sub(r"\s+", " ", (text or "")).strip().lower()


def clean_html(text):
    text = re.sub(r"<[^>]+>", " ", text or "")
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def _iso(struct):
    if not struct:
        return None
    return datetime.fromtimestamp(calendar.timegm(struct), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


_LOOSE_DATE_FORMATS = ("%B %d, %Y %H:%M:%S %z", "%b %d, %Y %H:%M:%S %z", "%B %d, %Y %H:%M:%S", "%b %d, %Y %H:%M:%S",
                       "%B %d, %Y", "%b %d, %Y", "%a, %m/%d/%Y - %H:%M")


def _loose_date(text):
    """Dates that feedparser can't read, such as Tax Foundation's "December 11, 2026 20:00:48 +0000".
    Returns a UTC time tuple (like feedparser's *_parsed fields) or None."""
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    if not s:
        return None
    for fmt in _LOOSE_DATE_FORMATS:
        try:
            dt = datetime.strptime(s, fmt)
        except ValueError:
            continue
        dt = dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
        return dt.utctimetuple()
    return None


def _not_future(ts):
    """Some feeds list upcoming events with future dates; treat those as 'now' so they sort sensibly."""
    if ts and ts > now_iso():
        return now_iso()
    return ts


def fetch_feed(source):
    """Download one feed. Returns a list of entry dicts (may be empty).
    Data sources (a `kind:` in sources.yaml) are read by apisources.py instead of as RSS."""
    if source.get("kind"):
        return apisources.fetch(source)
    if _is_nber(source["feed_url"]):
        return _fetch_nber(source)
    r = apisources.get_with_fallback(source["feed_url"], timeout=25, max_bytes=netsafe.FEED_MAX_BYTES,
                                     expect_feed=True)
    r.raise_for_status()
    entries = _parse_feed(r.content, source["feed_url"])
    return entries


def _is_nber(url):
    host = (urlparse(url).hostname or "").lower()
    return host == "nber.org" or host.endswith(".nber.org")


def _fetch_nber(source):
    """NBER's own feed. Since about Dec 8, 2026 nber.org has been down for maintenance (the feed redirected to
    /maintenance.html) and later redirected to back.nber.org, which drops the connection. While the official
    feed can't be read, new NBER working papers are taken from their RePEc/IDEAS listing instead
    (apisources.nber_repec). As soon as the official feed answers with items again, it is used."""
    problem = None
    try:
        r = apisources.get_with_fallback(source["feed_url"], timeout=25, max_bytes=netsafe.FEED_MAX_BYTES,
                                         expect_feed=True)
        if r.status_code >= 400:
            problem = f"HTTP {r.status_code}"
        elif "maintenance" in (r.url or "").lower():
            problem = "redirected to the NBER maintenance page"
        else:
            entries = _parse_feed(r.content, source["feed_url"])
            if entries:
                return _nber_drop_seen(entries)
            problem = "no feed items in the answer"
    except Exception as e:
        problem = f"{e.__class__.__name__}: {e}"[:200]
    try:
        return apisources.nber_repec(source)
    except Exception as e:
        raise RuntimeError(f"NBER feed unavailable ({problem}); RePEc/IDEAS fallback also failed ({e})"[:300])


def _nber_drop_seen(entries):
    """Official NBER feed: tag each item with its paper number and drop papers already stored from either
    path (official feed or the RePEc/IDEAS fallback), recorded in the shared seen file."""
    seen = apisources.nber_seen_load()
    out = []
    for e in entries:
        n = apisources.nber_number(e.get("link"), e.get("guid"))
        if n:
            e["nber_number"] = n
            if n in seen:
                continue
        out.append(e)
    return out


def _parse_feed(content, feed_url):
    parsed = feedparser.parse(content)
    entries = []
    for e in parsed.entries:
        raw_title = e.get("title", "")
        title = clean_html(raw_title)
        link = urljoin(feed_url, e.get("link", ""))  # turns "/news/x" into a full address
        # Some feeds (e.g. CMS) put an HTML link inside the title; use its real address.
        m = re.search(r'href=["\']([^"\']+)', raw_title)
        if m and ("%3C" in link or "<" in link or not link):
            link = urljoin(feed_url, m.group(1))
        if not title or not link or not netsafe.is_http_url(link):
            continue                       # only http(s) article links (never javascript:, data:, file:...)
        summary = clean_html(e.get("summary", "") or e.get("description", ""))
        entries.append({
            "guid": e.get("id") or e.get("guid") or link,
            "title": title,
            "link": link,
            "published": _not_future(_iso(e.get("published_parsed") or e.get("updated_parsed")
                                           or _loose_date(e.get("published") or e.get("updated")))),
            "summary": summary[:4000],
        })
    return entries


def fetch_article_text(url):
    """Try to download the article page and extract the main text. Returns '' on failure
    (paywalls, blocked pages, PDFs...), in which case the feed summary is used instead."""
    try:
        import trafilatura
        r = apisources.get_with_fallback(url, timeout=25, max_bytes=netsafe.PAGE_MAX_BYTES)
        if r.status_code != 200 or "html" not in r.headers.get("content-type", "html"):
            return ""
        # Pass the raw bytes so trafilatura detects the page's character encoding itself
        # (avoids garbled characters like "OFRâs" on pages that don't declare one).
        text = trafilatura.extract(r.content, include_comments=False, include_tables=False) or ""
        return text.strip()
    except Exception:
        return ""


def collect(con, sources=None, max_new=None, max_per_source=None, log=print):
    """Download all feeds. Insert up to max_new new items (newest first, spread across sources).
    Returns (new_item_ids, feed_edits, errors)."""
    sources = sources or config.load_sources()
    max_new = max_new or config.MAX_NEW_ITEMS
    max_per_source = max_per_source or config.MAX_PER_SOURCE
    now = datetime.now(timezone.utc)
    recheck_cutoff = (datetime.now(timezone.utc) - timedelta(days=config.RECHECK_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _download(src):
        try:
            return src, fetch_feed(src), None
        except apisources.SourceSkipped as e:          # e.g. no API key yet: not a failure
            return src, None, e
        except Exception as e:
            return src, None, e

    with ThreadPoolExecutor(max_workers=8) as pool:  # download feeds in parallel (faster)
        downloaded = list(pool.map(_download, sources))

    record_health(con, downloaded)
    candidates, edits, errors = {}, [], []
    for src, entries, err in downloaded:
        if isinstance(err, apisources.SourceSkipped):
            log(f"  - {src['name']}: skipped ({err})")
            continue
        if err is not None:
            errors.append(f"{src['name']}: {err}")
            log(f"  ! {src['name']}: could not read feed ({err})")
            continue
        fresh, seen_here = [], set()
        nber_src = _is_nber(src["feed_url"])
        nber_done = []          # NBER paper numbers already stored or stored now: remembered for both paths
        days = config.MAX_AGE_DAYS_RESEARCH if src["type"] == "research" else config.MAX_AGE_DAYS
        cutoff = now - timedelta(days=days)
        for ent in entries:
            # De-duplicate: same feed id, OR same link (ignoring #fragments), OR same headline from this source.
            link_key = ent["link"].split("#")[0]
            title_key = (src["name"], _norm(ent["title"]))
            if link_key in seen_here or title_key in seen_here:
                continue
            seen_here.update([link_key, title_key])
            row = con.execute(
                "SELECT * FROM items WHERE guid=? OR link=? OR (source=? AND title_hash=?) LIMIT 1",
                (ent["guid"], link_key, src["name"], _hash(ent["title"]))).fetchone()
            if nber_src:
                num = ent.get("nber_number") or apisources.nber_number(ent.get("link"), ent.get("guid"))
                if num and row is None:
                    # same paper stored earlier under the other path's link or title
                    for r2 in con.execute("SELECT * FROM items WHERE source=?", (src["name"],)).fetchall():
                        if apisources.nber_number(r2["link"], r2["guid"]) == num:
                            row = r2
                            break
                if num and row is not None:
                    nber_done.append(num)
                ent["_nber_num"] = num
            if row is not None:
                # Already stored: did the publisher change the headline or summary?
                if (row["published"] or row["fetched_at"]) >= recheck_cutoff:
                    title_changed = _norm(ent["title"]) != _norm(row["title"])
                    old_sum, new_sum = row["feed_summary"] or "", ent["summary"]
                    sum_changed = (old_sum and new_sum and
                                   difflib.SequenceMatcher(None, _norm(old_sum), _norm(new_sum)).ratio() < 0.9)
                    if title_changed or sum_changed:
                        edits.append({"item_id": row["id"], "old_title": row["title"], "old_text": old_sum,
                                      "new_title": ent["title"], "new_text": new_sum, "from_feed": True})
                continue
            if ent["published"]:
                if datetime.strptime(ent["published"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc) < cutoff:
                    continue
            fresh.append(ent)
        fresh.sort(key=lambda x: x["published"] or "9999", reverse=True)
        fresh.sort(key=lambda x: -x.get("priority", 0))       # stable: data sources rank their best items first
        if nber_src and nber_done:
            try:
                apisources.nber_seen_add(nber_done)
            except Exception:
                pass
        candidates[src["name"]] = (src, fresh[:(src.get("max_items") or max_per_source)])
        log(f"  {src['name']}: {len(entries)} in feed, {len(fresh)} new")

    # Round-robin across sources so one busy feed can't use up the whole budget. Data sources (SEC filings,
    # BLS, FRED...) have their own, separate allowance (MAX_DATA_ITEMS) so a busy news day can't crowd them out
    # and they can't crowd out the news.
    def _round_robin(group, limit):
        queues = [list(v[1]) for v in group]
        srcs = [v[0] for v in group]
        picked = []
        while len(picked) < limit and any(queues):
            for q, s in zip(queues, srcs):
                if q and len(picked) < limit:
                    picked.append((s, q.pop(0)))
        return picked

    data_group = [v for v in candidates.values() if v[0].get("kind") and v[0]["kind"] != "budget_lab"]
    news_group = [v for v in candidates.values() if v not in data_group]
    if max_new == config.MAX_NEW_ITEMS:          # normal scan: data sources have their own allowance
        chosen = _round_robin(data_group, config.MAX_DATA_ITEMS)
        chosen += _round_robin(news_group, max_new)
    else:                                        # scan.py --max N: N items in total
        chosen = _round_robin(data_group, min(max_new, config.MAX_DATA_ITEMS))
        chosen += _round_robin(news_group, max_new - len(chosen))

    new_ids = []
    last_page_host = None
    for src, ent in chosen:
        if ent.get("body_fn"):                       # e.g. the text of an SEC filing; fetched only for chosen items
            try:
                text = ent["body_fn"]() or ""
            except Exception:
                text = ""
            content_source = "feed summary"           # (so the page re-check never treats it as an article)
        elif ent.get("no_article"):                  # data points: the summary is the whole item
            text, content_source = "", "feed summary"
        else:
            host = (urlparse(ent["link"]).hostname or "").lower()
            if host and host == last_page_host:
                time.sleep(0.2)                  # be polite: same website as the previous article page
            text = fetch_article_text(ent["link"])
            last_page_host = host
            content_source = "article" if len(text) > 400 else "feed summary"
        content = text if (content_source == "article" or (ent.get("body_fn") and len(text) > 200)) else ent["summary"]
        cur = con.execute(
            """INSERT OR IGNORE INTO items (guid, source, category, type, title, link, published, fetched_at,
                   feed_summary, content, content_source, title_hash, content_hash, feed_hash, last_checked, paywalled)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (ent["guid"], src["name"], src["category"], src["type"], ent["title"], ent["link"].split("#")[0],
             ent["published"] or now_iso(), now_iso(), ent["summary"], content, content_source,
             _hash(ent["title"]), _hash(content), _hash(ent["summary"]), now_iso(), int(src["paywalled"])))
        if cur.lastrowid and cur.rowcount:
            if ent.get("_nber_num"):
                try:
                    apisources.nber_seen_add([ent["_nber_num"]])
                except Exception:
                    pass
            new_ids.append(cur.lastrowid)
            con.execute("UPDATE feed_health SET last_new_item=? WHERE source=?", (now_iso(), src["name"]))
            con.execute("INSERT INTO item_versions (item_id, title, content, content_hash, seen_at) VALUES (?,?,?,?,?)",
                        (cur.lastrowid, ent["title"], content, _hash(content), now_iso()))
    con.commit()
    return new_ids, edits, errors


def record_health(con, downloaded):
    """Remember, per feed, whether it worked this scan and how fresh its newest item is
    (shown in the dashboard's Source health panel). Never stops a scan."""
    try:
        now = now_iso()
        for src, entries, err in downloaded:
            con.execute("INSERT OR IGNORE INTO feed_health (source, feed_url, first_checked, consecutive_failures, "
                        "total_failures) VALUES (?,?,?,0,0)", (src["name"], src["feed_url"], now))
            if isinstance(err, apisources.SourceSkipped):      # not a failure: just explain why nothing was read
                con.execute("""UPDATE feed_health SET feed_url=?, last_checked=?, last_error=?,
                               consecutive_failures=0 WHERE source=?""",
                            (src["feed_url"], now, "skipped: " + str(err)[:280], src["name"]))
            elif err is not None:
                con.execute("""UPDATE feed_health SET feed_url=?, last_checked=?, last_error=?,
                               consecutive_failures=consecutive_failures+1, total_failures=total_failures+1
                               WHERE source=?""", (src["feed_url"], now, str(err)[:300], src["name"]))
            else:
                dates = [e["published"] for e in entries if e.get("published")]
                con.execute("""UPDATE feed_health SET feed_url=?, last_checked=?, last_ok=?, last_error=NULL,
                               consecutive_failures=0, entries_last=?, newest_entry=? WHERE source=?""",
                            (src["feed_url"], now, now, len(entries), max(dates) if dates else None, src["name"]))
        con.commit()
    except Exception as e:
        print(f"  (could not record source health: {e})")


def recheck_pages(con, limit=None, log=print):
    """Re-download a few recent article pages (oldest-checked first) and report real text changes."""
    limit = config.RECHECK_PAGES if limit is None else limit
    cutoff = (datetime.now(timezone.utc) - timedelta(days=config.RECHECK_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = con.execute(
        """SELECT * FROM items WHERE content_source='article' AND published >= ?
             AND coalesce(screened_out, 0) = 0
           ORDER BY last_checked ASC LIMIT ?""", (cutoff, limit)).fetchall()
    edits = []
    for row in rows:
        text = fetch_article_text(row["link"])
        con.execute("UPDATE items SET last_checked=? WHERE id=?", (now_iso(), row["id"]))
        if len(text) < 400 or _hash(text) == row["content_hash"]:
            continue
        ratio = difflib.SequenceMatcher(None, _norm(row["content"])[:20000], _norm(text)[:20000]).ratio()
        if ratio < 0.97:  # ignore tiny tweaks (typos, timestamps)
            edits.append({"item_id": row["id"], "old_title": row["title"], "old_text": row["content"],
                          "new_title": row["title"], "new_text": text})
    con.commit()
    log(f"  re-checked {len(rows)} recent article pages, {len(edits)} changed")
    return edits


def apply_edit(con, edit):
    """Save the new version of an edited article (keeps the old one in item_versions)."""
    if edit.get("from_feed"):
        # Headline/summary changed in the feed: update those; keep the full article text.
        con.execute("UPDATE items SET title=?, title_hash=?, feed_summary=?, feed_hash=? WHERE id=?",
                    (edit["new_title"], _hash(edit["new_title"]), edit["new_text"], _hash(edit["new_text"]),
                     edit["item_id"]))
        row = con.execute("SELECT content_source FROM items WHERE id=?", (edit["item_id"],)).fetchone()
        if row and row["content_source"] == "feed summary":
            con.execute("UPDATE items SET content=?, content_hash=? WHERE id=?",
                        (edit["new_text"], _hash(edit["new_text"]), edit["item_id"]))
    else:
        con.execute("UPDATE items SET title=?, title_hash=?, content=?, content_hash=? WHERE id=?",
                    (edit["new_title"], _hash(edit["new_title"]), edit["new_text"], _hash(edit["new_text"]),
                     edit["item_id"]))
    con.execute("INSERT INTO item_versions (item_id, title, content, content_hash, seen_at) VALUES (?,?,?,?,?)",
                (edit["item_id"], edit["new_title"], edit["new_text"], _hash(edit["new_text"]), now_iso()))
    con.commit()


if __name__ == "__main__":
    con = connect()
    ids, edits, errs = collect(con)
    print(f"Stored {len(ids)} new items; {len(edits)} edited items noticed; {len(errs)} feed errors.")
