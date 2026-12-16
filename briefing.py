"""Daily briefing: the top market-moving stories of the day, written by the AI.

scan.py calls maybe_write() after every scan. A briefing is written once per day, by the first
scan that finishes at or after briefing.after_hour (settings.yaml). It is saved:
  * in the database (dashboard "Briefing" tab)
  * as briefings/YYYY-MM-DD.md in the app folder
  * in the GitHub archive under Briefings/<YYYY>/<Month>/ (archive.py does that part)

Write one now (e.g. to test):   python briefing.py          (add --force to redo today's)
"""
if __name__ == "__main__":         # on the server, run as the app user even from `fly ssh console`
    import runas
    runas.drop_to_app()

import argparse
import json
import re
import sys
from datetime import datetime, timedelta, timezone

import config
import settings as S
from db import connect, now_iso

BRIEFINGS_DIR = config.BRIEFINGS_DIR          # briefings/ in the app folder (or on the data volume)

_MD_SPECIAL = re.compile(r"([\\`*_{}\[\]()<>#+!|~])")


def md_text(value):
    """Text from the AI or a feed, made safe to put in markdown: shown literally, never as a link, image,
    heading or HTML. (An article could contain instructions that make the AI write a link; this stops it.)"""
    t = re.sub(r"\s+", " ", str(value or "")).strip()
    t = _MD_SPECIAL.sub(r"\\\1", t)
    t = re.sub(r"(?i)(https?|ftp|mailto):", lambda m: m.group(1) + "&#58;", t)   # no bare-URL autolinks
    t = re.sub(r"(?i)\bwww\.", "www&#46;", t)
    return t


def md_link(label, url):
    """A markdown link to an http(s) article address (anything else is shown as plain text)."""
    u = str(url or "").strip()
    if not re.match(r"^https?://[^\s<>()]+$", u, re.I):
        return md_text(label)
    return f"[{md_text(label)}](<{u}>)"


def candidates(con, hours, limit=30):
    """One entry per repeat-story group, best impact first, from the last `hours` hours."""
    since = (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = [dict(r) for r in con.execute(
        """SELECT i.id, i.title, i.source, i.link, i.published, i.fetched_at,
                  coalesce(i.dup_cluster, i.id) AS cluster, a.summary, a.impact_score, a.market_direction,
                  a.market_sectors, a.market_notes, a.demo
           FROM items i JOIN analyses a ON a.item_id = i.id
           WHERE coalesce(i.screened_out, 0) = 0 AND (i.fetched_at >= ? OR i.published >= ?)
           ORDER BY a.impact_score DESC, i.published DESC""", (since, since))]
    groups = {}
    for r in rows:
        g = groups.setdefault(r["cluster"], dict(r, sources=[], links=[]))
        if r["source"] not in g["sources"]:
            g["sources"].append(r["source"])
            g["links"].append((r["source"], r["link"]))
    out = sorted(groups.values(), key=lambda g: (-(g["impact_score"] or 0), -len(g["sources"]),
                                                 g["published"] or ""))
    for g in out:
        g["sources"] = ", ".join(g["sources"])
    return out[:limit]


def render(day, data, picked, demo):
    d = datetime.strptime(day, "%Y-%m-%d")
    lines = [f"# Daily market briefing: {d.strftime('%A, %B')} {d.day}, {d.year}", ""]
    if demo:
        lines += ["> Demo mode (no API key): placeholder text.", ""]
    lines += [md_text(data.get("overview", "")), "", f"## Top {len(picked)} market-moving stories", ""]
    for n, (t, st) in enumerate(picked, 1):
        lines.append(f"### {n}. {md_text(t.get('headline') or st['title'])}")
        lines.append(f"**Impact {md_text(st.get('impact_score'))}/5 · market {md_text(t.get('direction', ''))}**"
                     f" · sectors: {md_text(t.get('sectors') or st.get('market_sectors') or '')}")
        lines.append("")
        lines.append(md_text(t.get("why_it_matters", "")))
        lines.append("")
        lines.append("Sources: " + " · ".join(md_link(s, u) for s, u in st["links"]))
        lines.append("")
    if data.get("watch_next"):
        lines += ["## What to watch next", "", md_text(data["watch_next"]), ""]
    lines.append(f"_Written {datetime.now().strftime('%B %-d, %Y at %-I:%M %p')} by Catalyst. "
                 "AI analysis, not investment advice._")
    return "\n".join(lines) + "\n"


def write(con, llm, day=None, log=print):
    """Write (or rewrite) the briefing for `day` (local date text). Returns the markdown or ''."""
    cfg = S.get("briefing", {})
    day = day or datetime.now().strftime("%Y-%m-%d")
    stories = candidates(con, int(cfg.get("lookback_hours", 24)))
    if not stories:
        log("  briefing: no analysed stories in the last day, nothing to write")
        return ""
    n = int(cfg.get("top_n", 5))
    data, err = None, None
    for attempt in range(2):  # one retry: a single malformed AI reply shouldn't spoil the day's briefing
        try:
            data = llm.briefing(stories, n)
            break
        except Exception as e:
            err = e
            log(f"  ! briefing: AI reply unusable on try {attempt + 1} ({e})")
    if data is None:
        log(f"  ! briefing: using the highest-scored stories instead ({err})")
        from llm import demo_briefing
        data = demo_briefing(stories, n)
        data["overview"] = "The AI briefing could not be written this time; these are the highest-scored stories."
        for t in data["top"]:
            t["why_it_matters"] = next((s["market_notes"] or s["summary"] for s in stories if s["id"] == t["id"]), "")
        data["watch_next"] = ""  # never show demo placeholder text in a real briefing
    by_id = {s["id"]: s for s in stories}
    picked = []
    for t in data.get("top") or []:
        if not isinstance(t, dict):
            continue
        try:
            st = by_id.get(int(str(t.get("id")).strip()))
        except (TypeError, ValueError):
            st = None
        if st and all(st["id"] != p[1]["id"] for p in picked):
            picked.append((t, st))
    for s in stories:  # the AI picked fewer than n (or ignored the ids): top up with the highest scores
        if len(picked) >= n:
            break
        if all(s["id"] != p[1]["id"] for p in picked):
            picked.append(({"headline": s["title"], "why_it_matters": s["market_notes"] or s["summary"],
                            "direction": s["market_direction"]}, s))
    picked = picked[:n]
    md = render(day, data, picked, llm.demo)
    con.execute("""INSERT INTO briefings (day, markdown, item_ids, model, demo, created_at) VALUES (?,?,?,?,?,?)
                   ON CONFLICT(day) DO UPDATE SET markdown=excluded.markdown, item_ids=excluded.item_ids,
                   model=excluded.model, demo=excluded.demo, created_at=excluded.created_at""",
                (day, md, json.dumps([p[1]["id"] for p in picked]), "demo" if llm.demo else config.MODEL,
                 int(llm.demo), now_iso()))
    con.commit()
    try:
        BRIEFINGS_DIR.mkdir(parents=True, exist_ok=True)
        (BRIEFINGS_DIR / f"{day}.md").write_text(md, encoding="utf-8")
    except Exception as e:
        log(f"  (could not save briefings/{day}.md: {e})")
    log(f"  briefing written for {day}: {len(picked)} stories (briefings/{day}.md)")
    return md


def maybe_write(con, llm, force=False, log=print):
    """Called after each scan. Returns True when a briefing was written."""
    cfg = S.get("briefing", {})
    if not cfg.get("enabled", True) and not force:
        return False
    now = datetime.now()
    day = now.strftime("%Y-%m-%d")
    if not force:
        if now.hour < int(cfg.get("after_hour", 15)):
            return False
        if con.execute("SELECT 1 FROM briefings WHERE day=?", (day,)).fetchone():
            return False
    return bool(write(con, llm, day, log=log))


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Write today's market briefing now.")
    ap.add_argument("--force", action="store_true", help="rewrite today's briefing if it exists")
    ap.add_argument("--demo", action="store_true")
    args = ap.parse_args()
    from llm import LLM
    con = connect()
    day = datetime.now().strftime("%Y-%m-%d")
    if con.execute("SELECT 1 FROM briefings WHERE day=?", (day,)).fetchone() and not args.force:
        print(f"Today's briefing already exists (briefings/{day}.md). Use --force to rewrite it.")
        sys.exit(0)
    md = write(con, LLM(demo=args.demo))
    print(md)
    try:
        import archive
        print(archive.run(con))
    except Exception as e:
        print(f"(archive: {e})")
