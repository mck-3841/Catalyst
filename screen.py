"""Cheap relevance screen that runs BEFORE the AI: skips opinion pieces, sponsored posts,
podcasts, events, forms and other low-value items so you don't pay to analyse them.
Rules live in settings.yaml (screening:). Skipped items are still stored and archived;
the dashboard shows them with "Show skipped items"."""
import re

import settings as S


# Federal Register notices that are paperwork, not news (the agencies' feeds carry them too)
_FR_PAPERWORK = re.compile(r"proposed collection|information collection|comment request|privacy act of 1974|"
                           r"sunshine act|advisory committee|agency information collection|submission for omb review")


def _pattern(words):
    parts = []
    for w in words or []:
        w = str(w).strip().lower()
        if not w:
            continue
        start = w.startswith("^")          # "^watch:" = only when the headline STARTS with it
        if start:
            w = w[1:]
        p = re.escape(w)
        if start:
            p = "^" + p
        elif w[0].isalnum():
            p = r"(?<![a-z0-9])" + p        # whole words only at the start ("form:" won't match "platform:")
        parts.append(p)                      # ...but endings may vary ("tariff" also matches "tariffs")
    return re.compile("|".join(parts)) if parts else None


def watch_terms():
    """Watchlist tickers/names also count as 'always keep'."""
    out = []
    for w in S.get("watchlist", []) or []:
        if isinstance(w, dict):
            out += [n for n in (w.get("names") or [])]
    return out


def check(item):
    """Returns '' to analyse the item, or a short reason why it was skipped."""
    cfg = S.get("screening", {}) or {}
    if not cfg.get("enabled", True):
        return ""
    title = (item.get("title") or "").lower()
    link = (item.get("link") or "").lower()
    text = (item.get("content") or item.get("feed_summary") or "")
    keep = _pattern(list(cfg.get("always_keep_keywords") or []) + watch_terms())
    if keep and (keep.search(title) or keep.search(text[:3000].lower())):
        return ""
    if "federalregister.gov" in link and _FR_PAPERWORK.search(title):
        return "routine Federal Register paperwork"      # built in: no settings change needed on a live server
    if item.get("category") in (cfg.get("skip_categories") or []):
        return f"category: {item.get('category')}"
    p = _pattern(cfg.get("skip_url_keywords"))
    m = p.search(link) if p else None
    if m:
        return f"link contains '{m.group(0)}'"
    p = _pattern(cfg.get("skip_title_keywords"))
    m = p.search(title) if p else None
    if m:
        return f"headline contains '{m.group(0)}'"
    words = len(re.findall(r"\w+", f"{item.get('title') or ''} {text}"))
    if words < int(cfg.get("min_words", 0) or 0):
        return f"almost no text ({words} words)"
    return ""


def screen_items(con, ids, log=print):
    """Mark skipped items in the database. Returns the ids that should be analysed."""
    keep = []
    for iid in ids:
        row = con.execute("SELECT * FROM items WHERE id=?", (iid,)).fetchone()
        if row is None:
            continue
        why = check(dict(row))
        con.execute("UPDATE items SET screened_out=?, screen_reason=? WHERE id=?", (1 if why else 0, why or None, iid))
        if why:
            log(f"  skipped ({why}): {row['source']}: {row['title'][:70]}")
        else:
            keep.append(iid)
    con.commit()
    return keep
