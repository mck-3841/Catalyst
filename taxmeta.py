"""Details for the Tax sub-tab (Research tab): what kind of document a Federal Register item is
(proposed rule, final rule, notice) and its key dates (effective date, comment deadline).

No AI is used. The details come from the free Federal Register API
(https://www.federalregister.gov/api/v1/documents/<document number>.json), one request per NEW document,
saved in the tax_meta table of the database, so a page load never downloads anything and a document is never
asked about twice. Run by the scan (scan.py, right after the feeds are read); you can also run it by hand:

  python taxmeta.py            fill in details for tax documents that don't have them yet
"""
if __name__ == "__main__":
    import runas
    runas.drop_to_app()

import re
import sys
import time
from datetime import date, datetime, timedelta, timezone

import apisources

TAX_CATEGORY = "Tax & Regulation"
FIELDS = "fields%5B%5D=document_number&fields%5B%5D=type&fields%5B%5D=effective_on&fields%5B%5D=comments_close_on&fields%5B%5D=publication_date"
API = "https://www.federalregister.gov/api/v1/documents/{doc}.json?" + FIELDS
MAX_PER_RUN = 40            # most documents asked about in one run (the rest are picked up by the next scan)
PAUSE_SEC = 0.4             # gentle on the API: one request at a time with a short pause

_DOC = re.compile(r"federalregister\.gov/(?:documents|d)/(?:\d{4}/\d{2}/\d{2}/)?([0-9A-Za-z][0-9A-Za-z\-]*\d)(?:/|$|\?|#)")

# Federal Register "type" -> the stage pill
STAGES = {"proposed rule": "Proposed rule", "rule": "Final rule", "notice": "Notice",
          "presidential document": "Notice"}
ANALYSIS = "Analysis"


def doc_number(link):
    """'https://www.federalregister.gov/documents/2026/12/14/2026-25336/slug' -> '2026-25336' (else None)."""
    m = _DOC.search(str(link or ""))
    return m.group(1) if m else None


def stage(link, doc_type):
    """Stage pill text for an item: Proposed rule, Final rule, Notice or Analysis (None while a Federal Register
    document's details haven't been downloaded yet)."""
    if doc_number(link):
        return STAGES.get(str(doc_type or "").strip().lower())
    return ANALYSIS


def _clean_date(v):
    try:
        return datetime.strptime(str(v)[:10], "%Y-%m-%d").strftime("%Y-%m-%d")
    except (TypeError, ValueError):
        return None


def fetch_doc(number):
    """One request for one document. Returns a dict, or None if the Federal Register has no such document."""
    import json
    try:
        r = apisources._get(API.replace("{doc}", number), max_bytes=200 * 1024, timeout=20)
    except apisources.ApiError as e:
        if "HTTP 404" in str(e):
            return None
        raise
    d = json.loads(r.content.decode("utf-8", errors="replace"))
    return {"doc_type": d.get("type"), "effective_on": _clean_date(d.get("effective_on")),
            "comments_close_on": _clean_date(d.get("comments_close_on")),
            "publication_date": _clean_date(d.get("publication_date"))}


def pending(con):
    """Federal Register tax items whose details aren't saved yet: [(document number, link)], newest first."""
    rows = con.execute("SELECT link FROM items WHERE category=? AND link LIKE '%federalregister.gov/%' "
                       "ORDER BY published DESC, id DESC", (TAX_CATEGORY,)).fetchall()
    have = {r[0] for r in con.execute("SELECT doc_number FROM tax_meta")}
    out, seen = [], set()
    for (link,) in rows:
        n = doc_number(link)
        if n and n not in have and n not in seen:
            seen.add(n)
            out.append((n, link))
    return out


def update(con, limit=MAX_PER_RUN, log=print, fetcher=None, pause=PAUSE_SEC):
    """Download the details of tax documents that have none yet (one request each) and save them.
    A document the API doesn't know is saved as 'missing' so it is not asked about again.
    A network error is not saved: that document is tried again on the next run. Returns how many were saved."""
    fetcher = fetcher or fetch_doc
    todo = pending(con)[:limit]
    saved = 0
    for i, (n, link) in enumerate(todo):
        if i and pause:
            time.sleep(pause)
        try:
            d = fetcher(n)
        except Exception as e:
            log(f"   tax details: {n}: {e.__class__.__name__}: {str(e)[:120]} (will retry next scan)")
            if "429" in str(e):
                break                       # rate limited: stop now, try again next scan
            continue
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        d = d or {}
        con.execute("INSERT OR REPLACE INTO tax_meta (doc_number, link, doc_type, effective_on, comments_close_on, "
                    "publication_date, fetched_at, status) VALUES (?,?,?,?,?,?,?,?)",
                    (n, link, d.get("doc_type"), d.get("effective_on"), d.get("comments_close_on"),
                     d.get("publication_date"), now, "ok" if d else "missing"))
        saved += 1
    if saved:
        con.commit()
    return saved


def load(con):
    """{document number: {doc_type, effective_on, comments_close_on}} for the page."""
    return {r["doc_number"]: dict(r) for r in con.execute("SELECT * FROM tax_meta")}


def upcoming(rows, today=None, days=90):
    """Items that take effect from today through the next `days` days, soonest first.
    rows: dicts with title, link, source and meta (see load) merged in as effective_on / doc_type."""
    today = today or date.today()
    end = today + timedelta(days=days)
    out = []
    for r in rows:
        d = _clean_date(r.get("effective_on"))
        if not d:
            continue
        dd = datetime.strptime(d, "%Y-%m-%d").date()
        if today <= dd <= end:
            out.append(dict(r, effective_on=d, days_left=(dd - today).days))
    return sorted(out, key=lambda r: (r["effective_on"], str(r.get("title"))))


def main():
    import db
    con = db.connect()
    todo = len(pending(con))
    n = update(con)
    print(f"[tax] {n} document(s) saved; {max(0, todo - n)} still waiting")
    return 0


if __name__ == "__main__":
    sys.exit(main())
