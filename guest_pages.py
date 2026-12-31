"""Pages everyone can see: Today (the landing view), About, a shared story, and saved filters."""
import html
import json
import os
import re

import pandas as pd
import streamlit as st

import browser
import ui

PREFS_COOKIE = "catalyst_prefs"
PREF_KEYS = ("f_sort", "f_cats", "f_sect", "f_min", "f_mytick")
_PREF_LISTS = {"f_cats", "f_sect"}          # multi-selects; every other key holds a single value


# ---------------------------------------------------------------- saved filters (in the browser)
def load_prefs(valid):
    """Put saved filter values into the widgets' state once per visit. valid = {key: allowed options}."""
    if st.session_state.get("_prefs_loaded"):
        return
    st.session_state["_prefs_loaded"] = True
    raw = browser.get_cookie(PREFS_COOKIE)
    if not raw:
        return
    try:
        p = json.loads(raw[:4000])
    except ValueError:
        return
    if not isinstance(p, dict):                  # the cookie is browser-controlled: accept only the expected shapes
        return
    for k in PREF_KEYS:
        if k not in p:
            continue
        v = p[k]
        opts = valid.get(k)
        if isinstance(v, list) != (k in _PREF_LISTS):
            continue                             # wrong shape for this widget (edited or stale cookie)
        if isinstance(v, list) and opts is not None:
            v = [x for x in v if x in opts]
        elif opts is not None and v not in opts:
            continue
        elif opts is None and not isinstance(v, str):
            continue
        if isinstance(v, str):
            v = v[:200]
        st.session_state[k] = v
    st.session_state["_prefs_saved"] = True


def save_prefs():
    p = {k: st.session_state.get(k) for k in PREF_KEYS if k in st.session_state}
    browser.queue_cookie(PREFS_COOKIE, json.dumps(p, separators=(",", ":")), days=365)
    st.session_state["_prefs_saved"] = True


def clear_prefs():
    browser.queue_cookie(PREFS_COOKIE, None)
    for k in PREF_KEYS:
        st.session_state.pop(k, None)
    st.session_state["_prefs_saved"] = False


def my_tickers():
    raw = st.session_state.get("f_mytick") or ""
    return [t.strip().upper().lstrip("$") for t in raw.replace(";", ",").split(",") if t.strip()][:20]


# ---------------------------------------------------------------- shared story (?story=ID)
def shared_story(items, local_fn):
    sid = st.query_params.get("story")
    if not sid:
        return
    try:
        sid = int(sid)
    except ValueError:
        return
    grp = items[items["story_id"] == sid].sort_values("published")
    if grp.empty:
        st.markdown('<div class="notice">That shared story link points to a story that is no longer stored.</div>',
                    unsafe_allow_html=True)
        return
    rows = "".join(
        f'<div class="sm" style="margin-top:8px"><span class="mut">{ui.esc(local_fn(r["published"]))}</span> &middot; '
        f'<b>{ui.esc(r["source"])}</b> &middot; <a href="{ui.href(r["link"])}" target="_blank" rel="noopener">'
        f'{ui.esc(r["title"])}</a>' + (f'<div class="sum" style="margin-top:4px">{ui.esc(r["summary"])}</div>'
                                       if isinstance(r.get("summary"), str) and r["summary"] else "") + "</div>"
        for _, r in grp.iterrows())
    st.markdown(ui.section("Shared story", f"{len(grp)} article{'s' if len(grp) != 1 else ''}"), unsafe_allow_html=True)
    st.markdown(ui.one_line(f'<article class="card"><div class="hl">{ui.esc(grp.iloc[-1]["title"])}</div>{rows}</article>'),
                unsafe_allow_html=True)
    if st.button("Close shared story", key="close_story"):
        del st.query_params["story"]
        st.rerun()


def story_link(story_id):
    return f"?story={int(story_id)}"


# ---------------------------------------------------------------- Today (landing view)
def render_today(briefs, news, top_movers, render_cards_fn, local_fn, calendar_html="", after_calendar=None,
                 write_briefing_fn=None):
    st.markdown(ui.section("Today", "price moves, the economic calendar, the daily briefing and top stories"),
                unsafe_allow_html=True)
    if top_movers:
        st.markdown('<div class="sm mut" style="margin:-4px 0 6px">Top movers among stocks, ETFs and commodities in '
                    'recent high-impact articles (5 trading days)</div>', unsafe_allow_html=True)
        st.markdown('<div class="tiles movers">' + "".join(ui.tile(s, q) for s, q in top_movers) + "</div>",
                    unsafe_allow_html=True)
    if calendar_html:
        st.markdown(ui.section("Economic calendar", "data releases, Fed decisions, Treasury auctions, earnings, tax dates")
                    + calendar_html, unsafe_allow_html=True)
        if after_calendar:
            after_calendar()                      # e.g. the admin's "Refresh calendar now" button
    if not briefs.empty:
        days = briefs["day"].tolist()
        st.markdown(ui.section("Daily briefing", str(days[0])), unsafe_allow_html=True)
        if len(days) > 1 or write_briefing_fn:
            c1, c2 = st.columns([3, 1], vertical_alignment="center")
            day = c1.selectbox("Briefing day", days, key="today_brief_day", label_visibility="collapsed") if len(days) > 1 else days[0]
            if write_briefing_fn:
                with c2:
                    write_briefing_fn()
        else:
            day = days[0]
        md = ui.clean(briefs[briefs["day"] == day].iloc[0]["markdown"]).replace("News Impact app", "Catalyst")
        with st.container(key="brief_today"):                # styled by .st-key-brief_today in ui.CSS
            st.markdown(ui.safe_briefing(md))
    elif write_briefing_fn:
        st.markdown(ui.section("Daily briefing", "written after the evening scan"), unsafe_allow_html=True)
        c1, c2 = st.columns([3, 1], vertical_alignment="center")
        c1.info("No briefing yet. One is written automatically after the evening scan, or click the button.")
        with c2:
            write_briefing_fn()
    recent = news[news["summary"].notna()] if "summary" in news else news
    if len(recent):
        cut = pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=3)
        rr = recent[pd.to_datetime(recent["published"], utc=True, errors="coerce") >= cut]
        rr = (rr if len(rr) >= 3 else recent).sort_values(["impact_score", "published"], ascending=[False, False]).head(6)
        st.markdown(ui.section("Top stories", "highest impact, last 3 days") + ui.grid(render_cards_fn(rr)),
                    unsafe_allow_html=True)


def top_movers(con, rows, symbols_fn, n=8):
    """Biggest 5-day moves among symbols in recent analysed, higher-impact articles. Cached prices only."""
    import quotes as QUOTES
    cut = pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=7)
    r = rows[(pd.to_datetime(rows["published"], utc=True, errors="coerce") >= cut) & rows["summary"].notna()
             & (rows["impact_score"].fillna(0) >= 3)].head(150)
    syms = []
    for rec in r.to_dict("records"):
        syms += symbols_fn(rec)
    syms = list(dict.fromkeys(syms))
    if not syms:
        return []
    q = QUOTES.get_quotes(con, syms, allow_fetch=False)
    ranked = sorted(q.items(), key=lambda kv: abs(kv[1].get("change_pct", 0)), reverse=True)
    return ranked[:n]


# ---------------------------------------------------------------- About
ABOUT = """
<div class="about">
<h2>About Catalyst</h2>
<p class="lead">Catalyst reads the day's business news and economic research, and uses AI to explain what each story
could mean for markets: which sectors and companies are exposed, how big the impact might be, and what changed
since the last report.</p>

<h3>How it works</h3>
<ol>
<li><b>Sources.</b> @@SCAN_TIMES@@ Catalyst reads @@N_SOURCES@@ enabled public feeds and data sources (including
@@N_API_SOURCES@@ custom data-source handlers covering Treasury, BLS, FRED, EIA, Yale Budget Lab, Harvard JCHS,
and keyless readers for World Bank Data360, USDA ERS Food Price Outlook and JODI Oil): central banks, government
statistics agencies, regulators, think tanks and industry publications. Resilient browser-profile fallback handles
strict servers, SQLite deduplication indexes keep scans fast, and a story carried by several outlets is analysed once.</li>
<li><b>Screening.</b> A rules-based screen sets aside opinion pieces, podcasts and sponsored content before any AI is used.</li>
<li><b>AI impact analysis.</b> Each remaining article is summarised and scored from 1 to 5 for market impact, with the
affected sectors, the likely direction and the tickers involved. Related articles are grouped into developing
stories, and Catalyst notes when a later article or an edit changes the facts.</li>
<li><b>Daily briefing.</b> After the evening scan, the AI writes a short briefing of the day's most market-relevant stories.</li>
<li><b>Prices.</b> Five-day price charts for the stocks, ETFs and commodities an article mentions come from Yahoo
Finance's public chart data and refresh hourly.</li>
<li><b>Prediction check.</b> An event study: for every stock the AI named, how much it beat or lagged the S&amp;P 500
over the 1, 3 and 5 trading days after the article, whether higher impact scores came before bigger moves, and how
often the AI's direction was right. A second view compares sector calls with sector ETFs.</li>
<li><b>Economic calendar.</b> The Today page lists the next two weeks of major data releases, Fed decisions, Treasury
auctions and earnings dates, and links each release that just came out to Catalyst's analysis of it.</li>
</ol>

<h3>Tickers and the "My tickers" filter</h3>
<p><b>How many tickers does Catalyst scan?</b> There is no fixed list of tickers that gets scanned. Catalyst scans articles,
then works out which stocks, ETFs and commodities each one is about, so the number of tickers in play depends on the news.
Symbols come from three places:</p>
<ul>
<li><b>The AI.</b> For each article it analyses, the AI names up to @@MAX_SYMBOLS@@ Yahoo Finance symbols the article is directly about.
Any symbol Yahoo does not recognise is dropped, so a wrong guess simply shows no chart.</li>
<li><b>A built-in recognition list of @@N_BUILTIN@@ symbols</b>, which Catalyst also looks for by name in the text: @@N_COMPANIES@@ well-known
companies, @@N_ETFS@@ ETFs, @@N_COMMODITIES@@ commodities and cryptocurrencies, and @@N_INDEXES@@ market indexes and rates (S&amp;P 500, Nasdaq,
Dow, VIX, 10-year yield, US dollar index).</li>
<li><b>The watchlist</b> in settings.yaml (@@WATCH_TEXT@@), which is always recognised, by symbol or company name.</li>
</ul>
<p>Tickers are used for the price charts on each story and for the ticker filters. They do not decide which articles are read.</p>
<p><b>What does the "My tickers" box in the filter sidebar do?</b> It filters what is already on the page; it does not add
anything to the scan. Type one or more symbols separated by commas, for example <code>NVDA, XLE, GC=F</code> (up to 20, upper or
lower case, a leading $ is fine). Catalyst then keeps only the News and Research items whose headline, text, AI summary or AI ticker list mentions
at least one of those symbols exactly. Company names are not matched in this box, so type the symbol (NVDA, not Nvidia). Click
<i>Save filters</i> to remember the box in this browser. It is separate from the settings.yaml watchlist, which is set by the site owner,
matches company names as well as symbols, and feeds the sidebar's "My watchlist" picker.</p>

<h3>Built with</h3>
<p>Python, Streamlit, SQLite with full-text search, xAI's Grok models, feedparser and trafilatura for reading feeds and
articles, and Yahoo Finance price data. It runs on a small Fly.io server, archives every article to a private GitHub
repository, and backs up nightly.</p>

<h3>Author</h3>
<p>Catalyst was designed and built by <b>Alexander McKeon</b>, a finance student at Roger Williams University, as a
personal project combining market analysis with software.</p>
<p>&ldquo;I was tired of seeing the same headlines across the major financial news outlets and wanted a more specialized, quick way to get news I would otherwise not see.&rdquo;</p>

<p class="mut sm">Catalyst is for information and education only. It is not investment advice. AI analysis can be wrong;
always read the original article.</p>
</div>
"""

ABOUT_CSS = """<style>
.about{max-width:760px;font-size:15px;line-height:1.6;color:#2A2E39;}
.about h2{font-size:28px;font-weight:800;letter-spacing:-.02em;margin:10px 0 8px;color:var(--ink);}
.about h3{font-size:18px;font-weight:700;margin:22px 0 6px;color:var(--ink);}
.about .lead{font-size:16.5px;color:#434651;}
.about ol,.about ul{padding-left:1.5em!important;margin:6px 0 10px!important;}   /* keep numbers and bullets on screen */
.about li{margin:6px 0;padding-left:2px;}
.about code{background:#F0F3FA;border-radius:4px;padding:1px 5px;font-size:13px;}
</style>"""


def _about_numbers():
    """Counts shown on the About page, read from the code and settings so they cannot go stale."""
    import tickers as TICK
    n_idx = len({v for v in TICK.ALIASES.values() if v.startswith("^") or v == "DX-Y.NYB"})
    n_co, n_etf, n_com = len(set(TICK.COMPANIES.values())), len(TICK.ETFS), len(TICK.COMMODITIES)
    try:
        import config
        import settings as S
        enabled_sources = config.load_sources()
        n_src = len(enabled_sources)
        n_api = sum(1 for s in enabled_sources if s.get("kind"))
        n_watch = len([w for w in (S.load().get("watchlist") or []) if isinstance(w, dict) and w.get("ticker")])
    except Exception:
        n_src, n_api, n_watch = 0, 0, 0
    src = (str(n_src) if n_src > 0 else "dozens of")
    api_src = str(n_api)
    times = []
    for part in (os.getenv("SCAN_TIMES") or "07:00,17:00").split(","):
        if re.fullmatch(r"\s*\d{1,2}:\d{2}\s*", part):
            times.append(part.strip())
    times = times or ["07:00", "17:00"]
    when = {1: "Once a day", 2: "Twice a day"}.get(len(times), f"{len(times)} times a day")
    scan_times = f"{when} ({' and '.join([', '.join(times[:-1]), times[-1]] if len(times) > 1 else times)} Eastern)"
    return {"SCAN_TIMES": html.escape(scan_times), "N_SOURCES": src, "N_API_SOURCES": api_src, "MAX_SYMBOLS": str(TICK.MAX_SYMBOLS), "N_COMPANIES": str(n_co), "N_ETFS": str(n_etf),
            "N_COMMODITIES": str(n_com), "N_INDEXES": str(n_idx), "N_BUILTIN": str(n_co + n_etf + n_com + n_idx),
            "N_WATCH": str(n_watch),
            "WATCH_TEXT": (f"{n_watch} stock{'' if n_watch == 1 else 's'} right now" if n_watch
                           else "empty right now")}


def about_html():
    html = ABOUT
    for k, v in _about_numbers().items():
        html = html.replace("@@" + k + "@@", v)
    return html


def render_about():
    st.markdown(ABOUT_CSS + ui.one_line(about_html()), unsafe_allow_html=True)
