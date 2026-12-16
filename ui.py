"""Catalyst's look: the stylesheet and the small HTML pieces (cards, charts, badges) the dashboard uses.
Pure functions with no Streamlit calls, so they are easy to test. Everything shown is plain text,
CSS or inline SVG: no emoji."""
import base64
import html
import re
from datetime import datetime, timezone

import tickers as TICK

# ---------------------------------------------------------------- colours
GREEN, RED, BLUE, INK, GRAY, LINE, SOFT = "#089981", "#F23645", "#2962FF", "#131722", "#787B86", "#E0E3EB", "#F8F9FD"
ICON_COLORS = ["#2962FF", "#7E57C2", "#FF9800", "#00ACC1", "#5D6B82", "#131722", "#3949AB", "#8D6E63", "#0288D1", "#AB47BC"]

# short "ticker prefix" shown before a headline, like TradingView's "NVDA:"
SHORT = {"CL=F": "WTI", "BZ=F": "BRENT", "NG=F": "GAS", "GC=F": "GOLD", "SI=F": "SILVER", "HG=F": "COPPER",
         "PL=F": "PLAT", "PA=F": "PALL", "ALI=F": "ALUM", "ZW=F": "WHEAT", "ZC=F": "CORN", "ZS=F": "SOY",
         "KC=F": "COFFEE", "SB=F": "SUGAR", "CC=F": "COCOA", "CT=F": "COTTON", "BTC-USD": "BTC", "ETH-USD": "ETH",
         "^GSPC": "SPX", "^IXIC": "NASDAQ", "^DJI": "DJI", "^VIX": "VIX", "^TNX": "US10Y", "DX-Y.NYB": "DXY"}

# emoji and decorative symbols are removed from anything the AI or a feed wrote
_DECOR = re.compile("[\U0001F000-\U0001FFFF\u2190-\u21FF\u2300-\u23FF\u25A0-\u25FF\u2600-\u27BF\u2900-\u297F"
                    "\u2B00-\u2BFF\uFE00-\uFE0F\u200D\u20E3]")


def clean(text):
    """Text with emoji / decorative symbols removed and spaces tidied."""
    if text is None or (isinstance(text, float) and text != text):
        return ""
    return re.sub(r"[ \t]{2,}", " ", _DECOR.sub("", str(text))).strip()


def esc(text):
    return html.escape(clean(text), quote=True)


def href(url):
    """A link address that is safe to put in href="...": http(s) only (anything else becomes '#'), escaped."""
    u = clean(url)
    if not re.match(r"^https?://[^\s]+$", u, re.I):
        return "#"
    return html.escape(u, quote=True)


_MD_IMAGE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
_MD_HTML_IMG = re.compile(r"<img\b[^>]*>", re.I)


def safe_briefing(md):
    """Briefing markdown for display: images are removed (they could load a tracking picture from any site),
    so only text and links remain. New briefings are escaped when written (briefing.py); this also covers
    briefings saved before that change."""
    md = _MD_IMAGE.sub(lambda m: m.group(1), md or "")
    return _MD_HTML_IMG.sub("", md)


def one_line(s):
    return re.sub(r"\s+", " ", s)


def short(sym):
    return SHORT.get(sym) or sym.lstrip("^").replace("=F", "")


def initials(label):
    letters = re.sub(r"[^A-Za-z0-9]", "", label or "")
    return (letters[:2] or "?").upper()


def color_for(seed):
    return ICON_COLORS[sum(ord(c) for c in str(seed)) % len(ICON_COLORS)]


def ago(ts):
    """'2026-11-14T23:11:00Z' -> '3 hours ago' (older than a week: 'Nov 14, 2026')."""
    try:
        dt = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return ""
    secs = (datetime.now(timezone.utc) - dt).total_seconds()
    if secs < -3600:                                   # dated in the future (events, releases)
        return "on " + dt.astimezone().strftime("%b %-d, %Y")
    secs = max(secs, 0)
    for unit, size in (("day", 86400), ("hour", 3600), ("minute", 60)):
        if secs >= size:
            n = int(secs // size)
            if unit == "day" and n >= 8:
                return dt.astimezone().strftime("%b %-d, %Y")
            return f"{n} {unit}{'s' if n != 1 else ''} ago"
    return "just now"


def icon(label, seed=None, size=32):
    return (f'<span class="ico" style="width:{size}px;height:{size}px;background:{color_for(seed or label)};'
            f'font-size:{round(size * 0.36)}px">{esc(initials(label))}</span>')


def impact(score):
    score = int(score or 1)
    name, cls = ("High", "hi") if score >= 4 else ("Medium", "md") if score == 3 else ("Low", "lo")
    labels = {1: "negligible", 2: "minor", 3: "notable", 4: "major", 5: "market-moving"}
    return f'<span class="imp {cls}" title="Impact score {score} of 5 ({labels[score]})">{name}</span>'


def badge(text, kind=""):
    return f'<span class="bdg {kind}">{esc(text)}</span>'


def arrow(direction):
    """Small inline triangle: green up, red down, gray otherwise."""
    d = str(direction or "").lower()
    if d == "positive":
        return f'<svg class="tri" viewBox="0 0 10 10"><path d="M5 1.5 9 8.5H1z" fill="{GREEN}"/></svg>'
    if d == "negative":
        return f'<svg class="tri" viewBox="0 0 10 10"><path d="M5 8.5 1 1.5h8z" fill="{RED}"/></svg>'
    return f'<svg class="tri" viewBox="0 0 10 10"><rect x="1" y="4" width="8" height="2" rx="1" fill="{GRAY}"/></svg>'


CHEVRON = (f'<svg class="chev" viewBox="0 0 8 12" width="7" height="11"><path d="M1.5 1.5 6 6l-4.5 4.5" fill="none" '
           f'stroke="{INK}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>')


def section(title, note=""):
    return (f'<div class="sec"><span class="sec-h"><span class="sec-t">{esc(title)}</span>{CHEVRON}</span>'
            + (f'<span class="sec-n">{esc(note)}</span>' if note else "") + "</div>")


# ---------------------------------------------------------------- charts
def sparkline(points, up, w=140, h=44, thick=1.6, pad=4):
    """Thin line with a soft fill and a dashed line at the first close, as an <img> data URI."""
    vals = [p[1] for p in points]
    lo, hi = min(vals), max(vals)
    span = (hi - lo) or 1.0
    n = len(vals)
    xs = [pad + i * (w - 2 * pad) / max(1, n - 1) for i in range(n)]
    ys = [pad + (hi - v) / span * (h - 2 * pad) for v in vals]
    col = GREEN if up else RED
    line = " ".join(f"{x:.1f},{y:.1f}" for x, y in zip(xs, ys))
    area = f"{xs[0]:.1f},{h} {line} {xs[-1]:.1f},{h}"
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}" preserveAspectRatio="none">'
           f'<defs><linearGradient id="g" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="{col}" stop-opacity="0.22"/>'
           f'<stop offset="1" stop-color="{col}" stop-opacity="0"/></linearGradient></defs>'
           f'<polygon points="{area}" fill="url(#g)"/>'
           f'<line x1="0" y1="{ys[0]:.1f}" x2="{w}" y2="{ys[0]:.1f}" stroke="#B2B5BE" stroke-width="0.8" stroke-dasharray="2 3"/>'
           f'<polyline points="{line}" fill="none" stroke="{col}" stroke-width="{thick}" stroke-linejoin="round" stroke-linecap="round"/>'
           f'<circle cx="{xs[-1]:.1f}" cy="{ys[-1]:.1f}" r="2.6" fill="{col}"/></svg>')
    return "data:image/svg+xml;base64," + base64.b64encode(svg.encode()).decode()


def _fmt(v):
    return f"{v:,.2f}" if abs(v) < 1000 else f"{v:,.0f}"


def tile(sym, q):
    """One compact price tile: symbol, 5-day % change (green/red), last price, thin chart."""
    pct = q["change_pct"]
    cls = "up" if pct > 0.005 else "dn" if pct < -0.005 else "fl"
    nm = TICK.label(sym) if TICK.label(sym) != sym else (q.get("name") or "")
    cur = f" {q['currency']}" if q.get("currency") and q["currency"] not in ("USD", "USX") else ""
    days = ", ".join(f"{d[5:]}: {_fmt(v)}" for d, v in q["points"])
    return (f'<div class="tile" title="{esc(nm)}: closes {esc(days)}"><div class="t1"><b>{esc(short(sym))}</b>'
            f'<span class="px">{_fmt(q["last"])}{esc(cur)}</span></div>'
            f'<div class="t2"><span class="chg {cls}">{pct:+.2f}%</span><span class="d5">5D</span></div>'
            f'<img alt="" src="{sparkline(q["points"], pct >= 0)}"/></div>')


def tiles(have, n_show):
    """Price tiles for a card: n_show visible, the rest behind a '+N more' toggle."""
    if not have:
        return ""
    out = '<div class="tiles">' + "".join(tile(s, q) for s, q in have[:n_show]) + "</div>"
    extra = have[n_show:]
    if extra:
        out += (f'<details class="more"><summary>+{len(extra)} more: {esc(", ".join(short(s) for s, _ in extra))}</summary>'
                f'<div class="tiles">' + "".join(tile(s, q) for s, q in extra) + "</div></details>")
    return out


# ---------------------------------------------------------------- cards
def _meta(row, local_fn):
    when = ago(row.get("published"))
    parts = [f'<span title="{esc(local_fn(row.get("published")))}">{esc(when)}</span>' if when else "", esc(row.get("source"))]
    return " &middot; ".join(p for p in parts if p)


def _flags(row):
    f = []
    if row.get("paywalled"):
        f.append(badge("Paywalled", "gray"))
    if row.get("versions") and row["versions"] > 1:
        f.append(badge("Edited", "gray"))
    if row.get("story_size") and row["story_size"] > 1:
        f.append(badge(f"Developing story, {int(row['story_size'])} items", "blue"))
    if row.get("demo"):
        f.append(badge("Demo, no API key", "amber"))
    for t in row.get("tickers") or []:
        f.append(badge(t, "chip"))
    return "".join(f)


def _details(row, others, label_fn):
    summary_label = "Full analysis"
    parts = []
    if row.get("type") == "research" and row.get("key_finding"):
        parts.append(f'<div class="blk"><div class="lb">Key finding</div>{esc(row["key_finding"])}</div>')
    sec = ", ".join(row.get("sectors") or [])
    mk = " &middot; ".join(x for x in (esc(row.get("market_magnitude")), ("horizon: " + esc(row.get("market_horizon"))) if row.get("market_horizon") else "") if x)
    parts.append(
        '<div class="cols3">'
        f'<div class="blk"><div class="lb">Other industries and sectors</div>{esc(row.get("industries"))}</div>'
        f'<div class="blk"><div class="lb">Global economy</div>{esc(row.get("global_economy"))}</div>'
        f'<div class="blk"><div class="lb">Stock market</div><b>{arrow(row.get("market_direction"))}{esc(str(row.get("market_direction") or "").capitalize())}</b>'
        f'{(" &middot; " + mk) if mk else ""}<br><i>{esc(row.get("market_sectors"))}</i><br>{esc(row.get("market_notes"))}'
        f'{("<br><span class=mut>Sectors: " + esc(sec) + "</span>") if sec else ""}</div></div>')
    if others:
        links = " &middot; ".join(f'<a href="{href(o["link"])}" target="_blank" rel="noopener">{esc(o["source"])}</a>' for o in others[:12])
        parts.append(f'<div class="blk"><div class="lb">Also reported by {len(others)} other outlet{"s" if len(others) != 1 else ""}</div>{links}</div>')
    if row.get("content_source") == "feed summary":
        parts.append('<div class="mut sm">Based on the feed summary (full text was not freely available).</div>')
    parts.append(f'<div class="mut sm">Impact score {int(row.get("impact_score") or 1)} of 5. AI analysis, not investment advice.</div>')
    return f'<details class="full"><summary>{summary_label}</summary>{"".join(parts)}</details>'


def prefix_symbol(row, have):
    """Ticker shown in front of the headline: first charted symbol, else first watchlist ticker."""
    if have:
        return short(have[0][0])
    tk = row.get("tickers") or []
    return tk[0] if tk else ""


def news_card(row, have, others, local_fn, n_show=3):
    pfx = prefix_symbol(row, have)
    ic = icon(pfx or row.get("source") or "?", pfx or row.get("source"))
    title = esc(row.get("title"))
    head = (f'<span class="pfx">{esc(pfx)}:</span> ' if pfx else "") + title
    body = ""
    if row.get("summary") is None or (isinstance(row.get("summary"), float)):
        body = '<div class="sum mut">Not analysed yet. It will be analysed on the next scan.</div>'
        imp_html, details = "", ""
    else:
        body = f'<div class="sum">{esc(row.get("summary"))}</div>'
        imp_html, details = impact(row.get("impact_score")), _details(row, others, local_fn)
    return one_line(
        f'<article class="card">'
        f'<div class="top">{ic}<div class="tx"><div class="meta">{_meta(row, local_fn)}</div>'
        f'<a class="hl" href="{href(row.get("link"))}" target="_blank" rel="noopener">{head}</a></div></div>'
        f'{body}<div class="flags">{imp_html}{_flags(row)}</div>{tiles(have, n_show)}{details}</article>')


def _sector_tags(row):
    """Small sector chips for a research card that has no chart (replaces the old placeholder box)."""
    secs = [x for x in (row.get("sectors") or []) if x][:2]
    return "".join(badge(x, "blue sec") for x in secs)


def idea_card(row, have, others, local_fn, n_show=3):
    """'Community ideas' style card: thumbnail on top, bold title, two-line gray excerpt, footer."""
    pfx = prefix_symbol(row, have)
    if have:
        sym, q = have[0]
        up = q["change_pct"] >= 0
        thumb = (f'<div class="thumb"><img alt="" src="{sparkline(q["points"], up, w=360, h=130, thick=2.2, pad=22)}"/>'
                 f'<span class="tchip">{esc(short(sym))} <b class="{"up" if up else "dn"}">{q["change_pct"]:+.2f}%</b></span></div>')
    else:
        thumb = ""          # no chart: no placeholder box (the source is shown in the footer below)
    excerpt = row.get("key_finding") or row.get("summary") or ""
    analysed = not (row.get("summary") is None or isinstance(row.get("summary"), float))
    title = (f'<span class="pfx">{esc(pfx)}:</span> ' if pfx else "") + esc(row.get("title"))
    foot_icon = icon(row.get("source") or "?", row.get("source"), 22)
    return one_line(
        f'<article class="card idea{"" if have else " nochart"}">'
        f'<a class="hl" href="{href(row.get("link"))}" target="_blank" rel="noopener">{title}</a>'
        f'<div class="ex">{esc(excerpt) if analysed else "Not analysed yet."}</div>'
        f'<div class="foot">{foot_icon}<span title="{esc(row.get("source"))}">{esc(row.get("source"))} &middot; {esc(ago(row.get("published")))}</span>'
        f'<span class="sp"></span>{impact(row.get("impact_score")) if analysed else ""}</div>'
        f'{thumb}'
        f'<div class="flags">{_sector_tags(row) if not have else ""}{_flags(row)}</div>{tiles(have[1:] if have else [], n_show)}'
        f'{_details(row, others, local_fn) if analysed else ""}</article>')


def update_card(u, local_fn):
    kind = "Follow-up" if u.get("kind") == "follow-up" else "Article edited"
    new = '<span class="bdg blue">New</span>' if not u.get("seen") else ""
    chg = '<span class="bdg amber">Impact changed</span>' if u.get("impact_changed") else ""
    links = []
    if u.get("kind") == "follow-up" and u.get("prev_link"):
        links.append(f'earlier: <a href="{href(u["prev_link"])}" target="_blank" rel="noopener">{esc(u.get("prev_source"))}</a>')
    if u.get("new_link"):
        links.append(f'latest: <a href="{href(u["new_link"])}" target="_blank" rel="noopener">{esc(u.get("new_source"))}</a>')
    note = f'<div class="mut sm"><i>{esc(u["impact_note"])}</i></div>' if u.get("impact_note") else ""
    return one_line(
        f'<article class="card upd"><div class="flags"><span class="bdg gray">{kind}</span>{chg}{new}'
        f'<span class="mut sm">{esc(local_fn(u.get("created_at")))}</span></div>'
        f'<div class="hl">{esc(u.get("headline"))}</div>'
        f'<div class="sum">{esc(u.get("what_changed"))}</div>'
        f'<div class="ba"><div><span class="lb">Before</span>{esc(u.get("old_claim"))}</div>'
        f'<div><span class="lb now">Now</span>{esc(u.get("new_claim"))}</div></div>{note}'
        f'<div class="mut sm">{" &middot; ".join(links)}</div></article>')


def grid(cards, cols3=True):
    return f'<div class="grid">{"".join(cards)}</div>' if cards else ""


# ---------------------------------------------------------------- Tax sub-tab (Research)
def _nice_date(s):
    """'2027-01-05' -> 'Jan 5, 2027' (empty if not a date)."""
    try:
        d = datetime.strptime(str(s)[:10], "%Y-%m-%d")
    except (TypeError, ValueError):
        return ""
    return f"{d:%b} {d.day}, {d.year}"


def _in_days(s, today):
    try:
        n = (datetime.strptime(str(s)[:10], "%Y-%m-%d").date() - today).days
    except (TypeError, ValueError):
        return ""
    if n == 0:
        return "today"
    return f"in {n} day{'s' if n != 1 else ''}" if n > 0 else ""


def stage_pill(stage):
    """Small muted pill: Proposed rule, Final rule, Notice or Analysis (nothing when unknown)."""
    return f'<span class="bdg gray stage">{esc(stage)}</span>' if stage else ""


def key_dates(meta, today):
    """Right-hand column of a tax row: effective date and comment deadline, when present."""
    meta = meta or {}
    parts = []
    eff, cc = meta.get("effective_on"), meta.get("comments_close_on")
    if eff:
        note = _in_days(eff, today)
        parts.append(f'<div class="kd1"><span class="lb">Effective</span><b>{esc(_nice_date(eff))}</b>'
                     f'{(" <span class=mut>" + esc(note) + "</span>") if note else ""}</div>')
    if cc:
        past = str(cc)[:10] < today.strftime("%Y-%m-%d")
        note = "" if past else _in_days(cc, today)
        parts.append(f'<div class="kd1"><span class="lb">{"Comments closed" if past else "Comments due"}</span>'
                     f'<b{" class=mut" if past else ""}>{esc(_nice_date(cc))}</b>'
                     f'{(" <span class=mut>" + esc(note) + "</span>") if note else ""}</div>')
    return "".join(parts)


def tax_card(row, stage, meta, local_fn, today):
    """One Tax row, built like a Research card (same title, excerpt and footer styles) with a key-dates column."""
    analysed = not (row.get("summary") is None or isinstance(row.get("summary"), float))
    excerpt = (row.get("key_finding") or row.get("summary")) if analysed else ""
    if not excerpt:
        excerpt = re.sub(r"\s+", " ", clean(row.get("text")))[:300]
    foot_icon = icon(row.get("source") or "?", row.get("source"), 22)
    dates = key_dates(meta, today)
    return one_line(
        f'<article class="card idea taxrow">'
        f'<div class="tl"><a class="hl" href="{href(row.get("link"))}" target="_blank" rel="noopener">{esc(row.get("title"))}</a>'
        f'<div class="ex">{esc(excerpt)}</div>'
        f'<div class="foot">{foot_icon}<span title="{esc(row.get("source"))}">{esc(row.get("source"))} &middot; {esc(ago(row.get("published")))}</span>'
        f'<span class="sp"></span>{stage_pill(stage)}'
        f'{impact(row.get("impact_score")) if analysed else ""}</div></div>'
        f'<div class="kd">{dates or "<span class=mut>No key dates</span>"}</div></article>')


def tax_strip(rows, days=90, max_rows=6):
    """Narrow strip above the Tax list: items that take effect in the next 90 days (hidden when empty).
    rows: dicts from taxmeta.upcoming (title, link, effective_on, days_left, stage)."""
    if not rows:
        return ""
    lines = []
    for r in rows[:max_rows]:
        n = r.get("days_left", 0)
        when = "today" if n == 0 else f"in {n} day" + ("s" if n != 1 else "")
        lines.append(f'<div class="ts-row"><span class="ts-d">{esc(_nice_date(r["effective_on"]))}</span>'
                     f'<span class="ts-n mut">{when}</span>'
                     f'{stage_pill(r.get("stage"))}'
                     f'<a href="{href(r.get("link"))}" target="_blank" rel="noopener">{esc(r.get("title"))}</a></div>')
    more = f'<div class="ts-more mut sm">and {len(rows) - max_rows} more</div>' if len(rows) > max_rows else ""
    return one_line(f'<div class="taxstrip"><div class="ts-h">Taking effect in the next {days} days '
                    f'<span class="mut">&middot; {len(rows)}</span></div>{"".join(lines)}{more}</div>')


def tax_list(cards):
    return f'<div class="taxlist">{"".join(cards)}</div>' if cards else ""


# ---------------------------------------------------------------- economic calendar (Today page)
CAL_KINDS = {"data": ("Data", "blue"), "fed": ("Fed", "amber"), "auction": ("Auction", "gray"),
             "earnings": ("Earnings", "chip"), "tax": ("Tax", "gray")}


def _cal_day(d, today):
    try:
        dd = datetime.strptime(str(d)[:10], "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return esc(d)
    n = (dd - today).days
    rel = "Today" if n == 0 else "Tomorrow" if n == 1 else "Yesterday" if n == -1 else ""
    return f"{dd:%a} {dd:%b} {dd.day}" + (f' <span class="mut">{rel}</span>' if rel else "")


def calendar_html(upcoming, released, today, empty_note=""):
    """Two columns: what is coming up (grouped by day) and what just came out, linked to the Catalyst item that
    reported it. Every value is escaped; links are http(s) only."""
    left = []
    last_day = None
    for e in upcoming:
        if e["day"] != last_day:
            left.append(f'<div class="cal-d">{_cal_day(e["day"], today)}</div>')
            last_day = e["day"]
        label, kind = CAL_KINDS.get(e.get("kind"), ("Event", "gray"))
        title = esc(e.get("title"))
        if e.get("link"):
            title = f'<a href="{href(e["link"])}" target="_blank" rel="noopener">{title}</a>'
        detail = f'<span class="cal-x mut">{esc(e.get("detail"))}</span>' if e.get("detail") else ""
        left.append(f'<div class="cal-r"><span class="bdg {kind}">{label}</span><span class="cal-t">{title}</span>'
                    f'{detail}</div>')
    if not left:
        left.append(f'<div class="quiet">{esc(empty_note or "Nothing scheduled in the next two weeks yet.")}</div>')
    right = []
    for e in released:
        it = e.get("item")
        if it:
            score = impact(it.get("impact_score")) if it.get("impact_score") else ""
            body = (f'<a href="{href(it.get("link"))}" target="_blank" rel="noopener">{esc(it.get("title"))}</a> {score}'
                    + (f'<div class="cal-x mut">{esc(it.get("summary"))}</div>' if it.get("summary") else ""))
        else:
            body = '<span class="mut">Not in Catalyst yet</span>'
        right.append(f'<div class="cal-r rel"><div><b>{esc(e.get("title"))}</b> '
                     f'<span class="mut sm">{_cal_day(e["day"], today)}</span></div><div class="sm">{body}</div></div>')
    if not right:
        right.append('<div class="quiet">Nothing released in the last week yet.</div>')
    return one_line(f'<div class="cal"><div class="cal-col"><div class="cal-h">Coming up, next 14 days</div>{"".join(left)}'
                    f'</div><div class="cal-col"><div class="cal-h">Just released, and how Catalyst rated it</div>'
                    f'{"".join(right)}</div></div>')


# ---------------------------------------------------------------- stylesheet
MARK = ("data:image/svg+xml;utf8,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Crect width='32' height='32' "
        "rx='8' fill='%23131722'/%3E%3Cpath d='M22.2 11.2A8 8 0 1 0 22.2 20.8' fill='none' stroke='%23fff' stroke-width='3.2' "
        "stroke-linecap='round'/%3E%3Ccircle cx='23' cy='16' r='2.2' fill='%232962FF'/%3E%3C/svg%3E")

CSS = """
<style>
:root{--ink:#131722;--gray:#787B86;--line:#E0E3EB;--soft:#F8F9FD;--blue:#2962FF;--green:#089981;--red:#F23645;
 --font:Inter,-apple-system,BlinkMacSystemFont,"SF Pro Text","Segoe UI",Roboto,Helvetica,Arial,sans-serif;}
html,body,.stApp,.stApp :where(p,span,div,a,li,label,button,input,textarea,select,h1,h2,h3,h4,summary,td,th):not([data-testid="stIconMaterial"]):not([class*="material-symbols"]):not(code){font-family:var(--font);}
.stApp code,.stApp pre{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;}
.stApp{background:#fff;color:var(--ink);-webkit-font-smoothing:antialiased;}
/* ---- hide Streamlit chrome ---- */
#MainMenu,footer,[data-testid="stDeployButton"],[data-testid="stDecoration"],.stDeployButton,
[data-testid="stStatusWidget"],[data-testid="stAppDeployButton"],[data-testid="stMainMenu"],[data-testid="stToolbarActions"],
[data-testid="stTabsScrollLeft"],[data-testid="stTabsScrollRight"],button[aria-label^="Scroll tabs"]{display:none!important;visibility:hidden!important;}
/* ---- hide Streamlit's "Press Enter to submit form" / "Press Enter to apply" hint in every text box ---- */
[data-testid="InputInstructions"],[data-testid="stTextInput"] [data-testid="InputInstructions"],
[data-testid="stNumberInput"] [data-testid="InputInstructions"],[data-testid="stTextArea"] [data-testid="InputInstructions"],
[data-testid="stForm"] [data-testid="InputInstructions"]{display:none!important;visibility:hidden!important;}
/* ---- top bar: Streamlit's own header becomes the bar; wordmark drawn on it; tabs sit in the middle ---- */
header[data-testid="stHeader"]{height:52px;background:rgba(255,255,255,.97);border-bottom:1px solid var(--line);z-index:990;}
header[data-testid="stHeader"]::before{content:"Catalyst";position:absolute;left:1.5rem;top:0;height:52px;display:flex;align-items:center;
 padding-left:34px;font-weight:800;font-size:21px;letter-spacing:-.03em;color:var(--ink);
 background:url("__MARK__") no-repeat left center/26px 26px;pointer-events:none;}
header[data-testid="stHeader"] [data-testid="stExpandSidebarButton"],header[data-testid="stHeader"] [data-testid="stSidebarCollapsedControl"]{position:relative;z-index:2;}
.block-container{padding:4.6rem 1.5rem 3rem!important;max-width:1360px!important;}
/* ---- nav (the tabs): works with Streamlit's older (baseweb) and newer (react-aria) tab markup ---- */
[role="tablist"]{gap:2px!important;border:none!important;background:#fff;box-shadow:none!important;}
[data-baseweb="tab-border"],[data-baseweb="tab-highlight"]{display:none!important;}
[role="tab"]{height:52px!important;padding:0 12px!important;color:var(--ink)!important;background:none!important;font-size:14px;font-weight:500;
 border:none!important;border-bottom:2px solid transparent!important;border-radius:0!important;display:inline-flex;align-items:center;box-shadow:none!important;}
[role="tab"] p,[role="tab"] div{font-size:14px!important;font-weight:inherit!important;color:inherit!important;}
[role="tab"]:hover{color:var(--blue)!important;background:var(--soft)!important;}
[role="tab"][aria-selected="true"]{font-weight:700;border-bottom-color:var(--ink)!important;}
[role="tab"]::after,[role="tab"]::before{display:none!important;}
[role="tablist"]>div:not([role="tab"]){display:none!important;}
@media (min-width:900px){
 [role="tablist"]{position:fixed;top:0;left:50%;transform:translateX(-50%);z-index:995;max-width:60vw;background:transparent;}
 .stApp:has([data-testid="stSidebar"][data-collapsed="false"]) [role="tablist"]{left:calc(50% + 150px);}
}
@media (max-width:899px){
 [role="tablist"]{position:fixed;top:52px;left:0;right:0;z-index:985;overflow-x:auto;padding:0 8px;border-bottom:1px solid var(--line)!important;}
 [role="tab"]{height:42px!important;padding:0 10px!important;white-space:nowrap;}
 .block-container{padding-top:6.6rem!important;padding-left:1rem!important;padding-right:1rem!important;}
 header[data-testid="stHeader"]::before{left:3.2rem;}
}
/* ---- sub-tabs inside a page (Research: All research / Tax): in the page, not in the fixed top bar ---- */
[role="tabpanel"] [role="tablist"],.stApp:has([data-testid="stSidebar"][data-collapsed="false"]) [role="tabpanel"] [role="tablist"]{
 position:static!important;transform:none!important;left:auto!important;right:auto!important;top:auto!important;max-width:none!important;
 z-index:auto!important;padding:0!important;overflow:visible!important;background:#fff;border-bottom:1px solid var(--line)!important;margin-bottom:14px;}
[role="tabpanel"] [role="tab"]{height:38px!important;padding:0 14px!important;}
[role="tabpanel"] [role="tab"] p,[role="tabpanel"] [role="tab"] div{font-size:13.5px!important;}
.card.idea.taxrow a.hl{min-height:0;}
/* ---- phones and small tablets: the top tab bar wraps onto two rows so no tab is hidden off-screen ---- */
@media (max-width:899px){
 [role="tablist"]:not([role="tabpanel"] [role="tablist"]){flex-wrap:wrap!important;overflow-x:visible!important;justify-content:center;padding:0 4px;height:auto!important;}
 
 [role="tablist"]:not([role="tabpanel"] [role="tablist"]) [role="tab"]{height:38px!important;padding:0 8px!important;font-size:13.5px;}
 [role="tablist"]:not([role="tabpanel"] [role="tablist"]) [role="tab"] p,[role="tablist"]:not([role="tabpanel"] [role="tablist"]) [role="tab"] div{font-size:13.5px!important;}
}
@media (max-width:599px){
 .block-container{padding-top:8.9rem!important;}   /* tab bar is two rows below 600px */
}
@media (max-width:359px){
 [role="tablist"]:not([role="tabpanel"] [role="tablist"]) [role="tab"]{padding:0 6px!important;font-size:13px;}
 [role="tablist"]:not([role="tabpanel"] [role="tablist"]) [role="tab"] p,[role="tablist"]:not([role="tabpanel"] [role="tablist"]) [role="tab"] div{font-size:13px!important;}
}
/* ---- sidebar ---- */
[data-testid="stSidebar"]{background:var(--soft);border-right:1px solid var(--line);}
[data-testid="stSidebar"] h2,[data-testid="stSidebar"] [data-testid="stHeading"] h2{font-size:12px;letter-spacing:.06em;text-transform:uppercase;color:var(--gray);font-weight:700;padding-top:.6rem;}
[data-testid="stSidebar"] label p,[data-testid="stWidgetLabel"] p{font-size:13px;color:var(--ink);font-weight:500;}
[data-testid="stSidebar"] [data-testid="stSidebarHeader"]{height:52px;}
/* ---- inputs and buttons ---- */
[data-baseweb="input"],[data-baseweb="select"]>div,[data-baseweb="base-input"],[data-testid="stDateInput"] [data-baseweb="input"]{border-radius:8px!important;border-color:var(--line)!important;background:#fff!important;}
[data-baseweb="tag"]{background:#EAF0FF!important;color:var(--blue)!important;border-radius:6px!important;}
[data-baseweb="tag"] *{color:var(--blue)!important;}
.stTextInput input{font-size:14px;}
.st-key-q_head div:has(>input),.st-key-q_head [data-baseweb="input"],.st-key-q_head [data-baseweb="base-input"],.st-key-q_head [data-testid="stTextInputRootElement"]{border-radius:999px!important;background:#F0F3FA!important;border:1px solid transparent!important;}
.st-key-q_head input{border-radius:999px!important;background:#F0F3FA!important;padding-left:18px!important;}
.st-key-q_head [data-testid="stTextInputRootElement"]:focus-within,.st-key-q_head [data-baseweb="input"]:focus-within{border-color:var(--blue)!important;background:#fff!important;}
.st-key-q_head [data-testid="stTextInputRootElement"]:focus-within input{background:#fff!important;}
.stButton>button,.stDownloadButton>button{border-radius:999px;border:1px solid var(--line);background:#fff;color:var(--ink);font-weight:600;font-size:14px;padding:.35rem 1.1rem;min-height:2.4rem;box-shadow:none;}
.stButton>button:hover{border-color:var(--ink);color:var(--ink);background:#fff;}
.stButton>button[kind="primary"],.stButton>button[data-testid="stBaseButton-primary"]{background:var(--ink);color:#fff;border-color:var(--ink);}
.stButton>button[kind="primary"]:hover,.stButton>button[data-testid="stBaseButton-primary"]:hover{background:#2A2E39;color:#fff;border-color:#2A2E39;}
.stButton>button p{font-size:14px;font-weight:600;}
[data-testid="stSidebar"] .stButton>button{padding:.35rem .5rem;}
[data-testid="stCheckbox"] label p{font-size:13.5px;}
[data-testid="stExpander"]{border:1px solid var(--line)!important;border-radius:10px!important;box-shadow:none;background:#fff;}
[data-testid="stExpander"] details,[data-testid="stExpander"] details summary,[data-testid="stExpander"] [data-testid="stExpanderDetails"]{border-color:var(--line)!important;border-width:0!important;}
[data-testid="stExpander"] details[open] summary{border-bottom:1px solid var(--line)!important;border-radius:0!important;}
[data-testid="stExpander"] summary{font-weight:600;font-size:14px;color:var(--ink)!important;}
[data-testid="stExpander"] summary p,[data-testid="stExpander"] summary span{color:var(--ink)!important;}
[data-testid="stAlert"]{border-radius:10px;border:1px solid var(--line);background:var(--soft);}
[data-testid="stMetric"]{border:1px solid var(--line);border-radius:10px;padding:10px 14px;}
[data-testid="stDataFrame"]{border:1px solid var(--line);border-radius:10px;overflow:hidden;}
hr{border-color:var(--line)!important;}
h1,h2,h3{letter-spacing:-.02em;color:var(--ink);}
[data-testid="stCaptionContainer"],[data-testid="stCaptionContainer"] p{color:#6A6D78!important;opacity:1!important;font-size:13px;}
[data-testid="stAlert"],[data-testid="stAlert"]>div{background:var(--soft)!important;color:var(--ink)!important;}
[data-testid="stAlert"] p{color:var(--ink)!important;}
[data-testid="stMarkdownContainer"] a{color:var(--blue);text-decoration:none;} [data-testid="stMarkdownContainer"] a:hover{text-decoration:underline;}
.guest-foot{margin:40px 0 8px;padding-top:16px;border-top:1px solid var(--line);text-align:center;color:#9598A1;font-size:12.5px;}
/* ---- page pieces ---- */
.sec{display:flex;align-items:baseline;flex-wrap:wrap;gap:4px 10px;margin:22px 0 10px;}
.sec-h{display:inline-flex;align-items:center;gap:8px;white-space:nowrap;}
.sec-t{font-size:24px;font-weight:700;letter-spacing:-.02em;color:var(--ink);}
.sec .chev{margin-top:3px;} .sec-n{font-size:13px;color:var(--gray);margin-left:6px;}
.quiet{color:var(--gray);font-size:13px;margin:18px 0 -4px;}
.notice{border:1px solid var(--line);background:var(--soft);border-radius:10px;padding:9px 14px;font-size:13.5px;color:#434651;margin:6px 0 10px;}
.notice b{color:var(--ink);} .notice.amber{background:#FFF8E6;border-color:#F5DFA6;color:#7A5200;}
.scanmeta{color:var(--gray);font-size:13px;padding-top:9px;}
/* ---- card grid: 3 columns on desktop, 2 on tablets, 1 on phones ---- */
.grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:16px;align-items:stretch;margin-bottom:8px;}
@media (max-width:1100px){.grid{grid-template-columns:repeat(2,minmax(0,1fr));}}
@media (max-width:680px){.grid{grid-template-columns:minmax(0,1fr);gap:12px;}}
.card{background:#fff;border:1px solid var(--line);border-radius:12px;padding:16px;transition:box-shadow .15s,border-color .15s;min-width:0;
 display:flex;flex-direction:column;}
/* "Full analysis" sits at the bottom, so the links line up across a row of equal-height cards */
.card>details.full{margin-top:auto;}
.card>.top .hl,.card.upd>.hl{min-height:2.6em;}
.card>.sum{min-height:4.35em;}
.card:hover{border-color:#C9CCD6;box-shadow:0 2px 14px rgba(19,23,34,.07);}
.card .top{display:flex;gap:12px;align-items:flex-start;}
.ico{flex:none;border-radius:50%;color:#fff;display:inline-flex;align-items:center;justify-content:center;font-weight:700;letter-spacing:.02em;}
.tx{min-width:0;flex:1;}
.meta{font-size:12.5px;color:var(--gray);margin-bottom:3px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}
a.hl,div.hl{display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;font-size:16px;line-height:1.3;font-weight:700;color:var(--ink);letter-spacing:-.01em;}
[data-testid="stMarkdownContainer"] a.hl,a.hl{color:var(--ink)!important;text-decoration:none!important;}
[data-testid="stMarkdownContainer"] a.hl:hover,a.hl:hover{color:var(--blue)!important;}
.card.idea a.hl{-webkit-line-clamp:2;margin:0 0 6px;min-height:2.6em;}
/* research cards without a chart have no header box; sector chips sit in the flags row */
.bdg.sec{font-weight:600;} .card.upd div.hl{margin:8px 0 4px;}
.pfx{color:var(--ink);}
.sum{font-size:13.5px;line-height:1.45;color:#434651;margin-top:10px;display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;overflow:hidden;}
.card.upd .sum{-webkit-line-clamp:unset;display:block;margin-top:2px;}
.ex{font-size:13.5px;line-height:1.45;color:var(--gray);display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;min-height:2.9em;}
.flags{display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin-top:10px;}
.flags:empty{display:none;}
.bdg,.imp{display:inline-block;font-size:11.5px;font-weight:600;line-height:1;padding:4px 8px;border-radius:6px;background:#F0F3FA;color:#434651;white-space:nowrap;}
.imp.hi{background:#FFF1DB;color:#B25E00;} .imp.md{background:#E8EEFF;color:var(--blue);} .imp.lo{background:#F0F3FA;color:#6A6D78;}
.bdg.blue{background:#E8EEFF;color:var(--blue);} .bdg.amber{background:#FFF1DB;color:#B25E00;} .bdg.gray{background:#F0F3FA;color:#6A6D78;}
.bdg.chip{background:#fff;border:1px solid var(--line);color:var(--ink);font-weight:700;}
.mut{color:var(--gray);} .sm{font-size:12.5px;} i{color:#555a66;}
.tri{width:9px;height:9px;margin-right:5px;vertical-align:-1px;}
/* ---- price tiles (the 5-day charts) ---- */
.tiles{display:flex;gap:8px;margin-top:12px;}
/* Today's top movers: a grid that wraps (4 across on a computer, 2 across on a phone) */
.tiles.movers{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px;margin:0 0 8px;}
@media (max-width:700px){.tiles.movers{grid-template-columns:repeat(2,minmax(0,1fr));gap:8px;}}
.tile{container-type:inline-size;flex:1 1 0;min-width:0;border:1px solid var(--line);border-radius:10px;padding:8px 9px 4px;background:#fff;}
.tile .t1{display:flex;justify-content:space-between;align-items:baseline;gap:6px;font-size:12.5px;}
.tile .t1 b{font-weight:700;color:var(--ink);overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0;}
.tile .px{font-size:11.5px;color:var(--gray);white-space:nowrap;flex:none;}
@container (max-width:112px){.tile .px{display:none;}}
.tile .t2{display:flex;align-items:center;gap:6px;margin-top:3px;} .tile .d5{font-size:10px;letter-spacing:.05em;color:var(--gray);}
.tile img{display:block;width:100%;height:38px;margin-top:4px;object-fit:fill;}
.chg{font-size:12px;font-weight:700;padding:2px 6px;border-radius:5px;white-space:nowrap;}
.chg.up{color:var(--green);background:#E5F5F2;} .chg.dn{color:var(--red);background:#FEECEE;} .chg.fl{color:var(--gray);background:#F0F3FA;}
.up{color:var(--green);} .dn{color:var(--red);}
/* ---- toggles inside a card ---- */
details.full,details.more{margin-top:12px;}
details>summary{cursor:pointer;list-style:none;font-size:13px;font-weight:600;color:var(--blue);user-select:none;}
details>summary::-webkit-details-marker{display:none;}
details.full>summary::after{content:"";display:inline-block;width:6px;height:6px;border-right:1.6px solid var(--blue);border-bottom:1.6px solid var(--blue);transform:rotate(45deg);margin:0 0 3px 8px;}
details.full[open]>summary::after{transform:rotate(-135deg);margin-bottom:-2px;}
details.more>summary{color:var(--gray);font-weight:500;font-size:12.5px;}
details.full .blk{font-size:13.5px;line-height:1.5;color:#2A2E39;margin-top:12px;}
details.full .lb,.ba .lb{display:block;font-size:11px;font-weight:700;letter-spacing:.06em;text-transform:uppercase;color:var(--gray);margin-bottom:3px;}
.cols3{display:block;}
.ba{display:grid;gap:8px;margin:10px 0 8px;font-size:13px;line-height:1.45;}
.ba>div{background:var(--soft);border-radius:8px;padding:8px 10px;} .ba .lb.now{color:var(--blue);}
/* ---- idea cards (research) ---- */
.card.idea{padding:16px 0 12px;overflow:hidden;} .card.idea>*:not(.thumb){margin-left:16px;margin-right:16px;}
.card.idea .thumb{position:relative;background:var(--soft);border-top:1px solid var(--line);border-bottom:1px solid var(--line);height:132px;overflow:hidden;margin-top:12px;}
.card.idea .thumb img{width:100%;height:132px;object-fit:fill;display:block;}
.tchip{position:absolute;left:12px;top:10px;background:#fff;border:1px solid var(--line);border-radius:6px;font-size:12px;font-weight:700;padding:3px 7px;}
.foot{display:flex;align-items:center;gap:8px;margin-top:12px;font-size:12.5px;color:var(--gray);}
.foot span:not(.ico):not(.sp):not(.imp){white-space:normal;overflow-wrap:anywhere;min-width:0;line-height:1.35;}   /* long source names wrap instead of ending in "..." */ .foot .sp{flex:1;} .foot .imp{flex:none;}
.card.idea .flags{margin-top:8px;} .card.idea .tiles{margin-top:10px;} .card.idea details.full{margin-bottom:14px;}
.card.idea>.foot{margin-bottom:2px;} .card.idea>.thumb+.flags{margin-top:12px;} .card.idea{padding-bottom:12px;}
/* ---- Tax sub-tab: rows built from the research card, with a key-dates column ---- */
.taxlist{display:flex;flex-direction:column;gap:12px;margin-bottom:8px;}
.card.idea.taxrow{display:grid;grid-template-columns:minmax(0,1fr) 190px;padding:14px 0;align-items:stretch;}
.card.idea.taxrow>.tl{margin-left:16px;margin-right:16px;min-width:0;display:flex;flex-direction:column;}
.card.idea.taxrow>.kd{margin-left:0;margin-right:16px;border-left:1px solid var(--line);padding-left:14px;font-size:12.5px;color:#434651;display:flex;flex-direction:column;gap:10px;justify-content:center;}
.card.idea.taxrow .tl .ex{min-height:0;} .card.idea.taxrow .tl .foot{margin-top:auto;padding-top:10px;}
.kd1 .lb{display:block;font-size:11px;font-weight:700;letter-spacing:.06em;text-transform:uppercase;color:var(--gray);margin-bottom:2px;}
.kd1 b{font-size:13.5px;color:var(--ink);} .kd1 b.mut{color:var(--gray);font-weight:600;}
.bdg.stage{font-size:11px;font-weight:600;padding:3px 7px;background:#F0F3FA;color:#6A6D78;}
.cal{display:grid;grid-template-columns:minmax(0,1.1fr) minmax(0,1fr);gap:16px;margin:4px 0 16px;}
.cal-col{border:1px solid var(--line);border-radius:12px;padding:10px 14px 12px;background:#fff;}
.cal-h{font-size:12px;font-weight:700;letter-spacing:.05em;text-transform:uppercase;color:var(--gray);margin-bottom:4px;}
.cal-d{font-size:13px;font-weight:700;color:var(--ink);margin:10px 0 2px;}
.cal-r{display:flex;flex-wrap:wrap;align-items:baseline;gap:6px;font-size:13.5px;padding:3px 0;}
.cal-r.rel{display:block;border-top:1px solid var(--line);padding:8px 0;}
.cal-r.rel:first-of-type{border-top:0;}
.cal-r a{color:var(--ink);text-decoration:none;}
.cal-r a:hover{color:var(--blue);text-decoration:underline;}
.cal-t{font-weight:600;}
.cal-x{font-size:12.5px;}
@media (max-width:900px){.cal{grid-template-columns:1fr;}}
.taxstrip{border:1px solid var(--line);border-radius:10px;background:var(--soft);padding:8px 14px;margin:4px 0 14px;max-width:760px;font-size:13px;}
.ts-h{font-size:11px;font-weight:700;letter-spacing:.06em;text-transform:uppercase;color:var(--gray);margin-bottom:4px;}
.ts-row{display:flex;align-items:center;gap:10px;padding:3px 0;min-width:0;}
.ts-d{flex:none;font-weight:700;color:var(--ink);min-width:86px;} .ts-n{flex:none;min-width:70px;font-size:12px;}
.ts-row a{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--ink)!important;text-decoration:none!important;}
.ts-row a:hover{color:var(--blue)!important;} .ts-more{padding-top:2px;}
@media (max-width:680px){
 .card.idea.taxrow{grid-template-columns:minmax(0,1fr);}
 .card.idea.taxrow>.kd{margin:10px 16px 0;border-left:0;border-top:1px solid var(--line);padding:10px 0 0;flex-direction:row;flex-wrap:wrap;gap:6px 18px;}
 .ts-n{display:none;}
}
/* ---- phone: search + Run scan share one row ---- */
@media (max-width:680px){
 .st-key-toolbar [data-testid="stHorizontalBlock"]{flex-direction:row!important;flex-wrap:nowrap!important;gap:8px!important;}
 .st-key-toolbar [data-testid="stColumn"]{min-width:0!important;width:auto!important;flex:1 1 auto!important;}
 .st-key-toolbar [data-testid="stColumn"]:nth-child(2){display:none!important;}
 .st-key-toolbar [data-testid="stColumn"]:nth-child(3){flex:0 0 104px!important;}
}
/* ---- briefing text ---- */
/* the daily briefing (a keyed container, so these rules really reach the markdown inside it) */
[class*="st-key-brief"]{max-width:820px;}
[class*="st-key-brief"] h1{font-size:26px!important;line-height:1.25!important;}
[class*="st-key-brief"] h2{font-size:19px!important;margin-top:1.4em;}
[class*="st-key-brief"] h3{font-size:16px!important;margin-top:1.2em;}
@media (max-width:700px){[class*="st-key-brief"] h1{font-size:21px!important;}
 [class*="st-key-brief"] h2{font-size:17px!important;} [class*="st-key-brief"] h3{font-size:15px!important;}}
.skip{border:1px solid var(--line);border-radius:10px;padding:10px 14px;margin-bottom:8px;font-size:13.5px;}
.pill-row{display:flex;gap:8px;flex-wrap:wrap;margin:6px 0 12px;}
</style>
""".replace("__MARK__", MARK)
