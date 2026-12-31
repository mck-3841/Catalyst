"""Catalyst: the dashboard.  streamlit run app.py"""
import base64
import re
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pandas as pd
import streamlit as st

import admin_pages
import auth
import budget
import guest_pages as GP
import health
import quotes as QUOTES
import sectors as SECT
import settings as S
import taxmeta as TAXM
import tickers as TICK
import ui
from config import APP_DIR, has_api_key
from db import connect, fmt_duration

try:                                                   # browser-tab icon: a small mark, no emoji
    from PIL import Image
    _ICON = Image.open(APP_DIR / "assets" / "catalyst-icon.png")
except Exception:
    _ICON = None
st.set_page_config(page_title="Catalyst", page_icon=_ICON, layout="wide", initial_sidebar_state="auto")
st.markdown(ui.CSS, unsafe_allow_html=True)

# ---------------- sign-in (only when ADMIN_PASSWORD / GUEST_PASSWORD are set, e.g. on Fly.io) ----------------
auth.bootstrap()                                     # remembered sign-in, invite links, revoked sessions
if auth.enabled() and not auth.role():
    try:
        _mark = base64.b64encode((APP_DIR / "assets" / "catalyst-mark.svg").read_bytes()).decode()
    except OSError:
        _mark = ""
    auth.login_screen(_mark)                         # stops here until a correct password is entered
ADMIN = auth.is_admin()                              # always True locally when no passwords are set
GUEST = not ADMIN
if ADMIN and auth.needs_2fa_setup():                 # server: the admin must turn on two-step sign-in first
    admin_pages.render_required_2fa()                # stops here until it is on
if ADMIN:
    admin_pages.show_new_codes()                     # recovery codes, shown once right after they're made

S.load(reload=True)                                  # pick up settings.yaml edits on every refresh
CHARTS_ON = bool(S.get("charts.enabled", True))      # settings.yaml -> charts: enabled


def _plural(n, word):
    """1 change, 2 changes."""
    return word if n == 1 else word + "s"


def local(ts):
    """UTC text -> 'Thu Nov 12, 5:04 PM' in this computer's time zone."""
    if not ts or (isinstance(ts, float) and pd.isna(ts)):
        return ""
    try:
        dt = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).astimezone()
        return dt.strftime("%a %b %-d, %Y %-I:%M %p")
    except (TypeError, ValueError):
        return str(ts)


def watch_pattern():
    """{ticker: compiled pattern} from settings.yaml's watchlist."""
    out = {}
    for w in S.load().get("watchlist") or []:
        if not isinstance(w, dict) or not w.get("ticker"):
            continue
        t = str(w["ticker"]).strip().upper()
        parts = [r"(?<![A-Za-z0-9$])\$?" + re.escape(t) + r"(?![A-Za-z0-9])"]
        names = [re.escape(str(n)) for n in (w.get("names") or []) if str(n).strip()]
        if names:
            parts.append(r"(?i:\b(?:" + "|".join(names) + r")\b)")
        out[t] = re.compile("|".join(parts))
    return out


@st.cache_data(ttl=120, show_spinner=False)
def load():
    """Everything the dashboard pages need, for the last dashboard.days days only (settings.yaml), so memory
    and load time stay flat as the database grows. The Search tab still searches every stored article."""
    con = connect()
    days = max(7, int(S.get("dashboard.days", 120) or 120))
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    items = pd.read_sql_query(
        """WITH recent AS (SELECT * FROM items WHERE published >= :since OR fetched_at >= :since),
                ver AS (SELECT item_id, COUNT(*) AS n FROM item_versions
                        WHERE item_id IN (SELECT id FROM recent) GROUP BY item_id),
                sz AS (SELECT story_id, COUNT(*) AS n FROM recent WHERE story_id IS NOT NULL GROUP BY story_id)
           SELECT i.id, i.source, i.category, i.type, i.title, i.link, i.published, i.content_source,
                  i.paywalled, i.story_id, coalesce(i.screened_out, 0) AS screened_out, i.screen_reason,
                  coalesce(i.dup_cluster, i.id) AS cluster,
                  substr(coalesce(i.content, i.feed_summary, ''), 1, 2000) AS text, a.*,
                  coalesce(ver.n, 0) AS versions, coalesce(sz.n, 1) AS story_size
           FROM recent i LEFT JOIN analyses a ON a.item_id=i.id
           LEFT JOIN ver ON ver.item_id=i.id LEFT JOIN sz ON sz.story_id=i.story_id
           ORDER BY i.published DESC""", con, params={"since": since})
    updates = pd.read_sql_query(
        """SELECT u.*, n.title AS new_title, n.link AS new_link, n.source AS new_source,
                  p.title AS prev_title, p.link AS prev_link, p.source AS prev_source
           FROM story_updates u LEFT JOIN items n ON n.id=u.item_id LEFT JOIN items p ON p.id=u.prev_item_id
           WHERE u.created_at >= ? ORDER BY u.id DESC""", con, params=(since,))
    runs = pd.read_sql_query("SELECT * FROM runs ORDER BY id DESC LIMIT 20", con)
    timing = pd.read_sql_query("SELECT * FROM scan_runs ORDER BY id DESC LIMIT 30", con)
    briefs = pd.read_sql_query("SELECT day, markdown, demo, created_at FROM briefings ORDER BY day DESC", con)
    src_health = pd.DataFrame(health.report(con))
    con.close()
    items["item_id"] = items["id"]
    items["sectors"] = [SECT.tags_for(r) if pd.notna(r.get("summary")) else []
                        for r in items[["sector_tags", "market_sectors", "summary"]].to_dict("records")]
    pats = watch_pattern()
    blobs = (items["title"].fillna("") + " " + items["text"].fillna("") + " " + items["summary"].fillna("") + " "
             + items["market_sectors"].fillna("") + " " + items["market_notes"].fillna(""))
    ai_syms = items["tickers"] if "tickers" in items.columns else pd.Series([None] * len(items))
    items["ai_symbols"] = [None if (v is None or (isinstance(v, float) and pd.isna(v))) else v for v in ai_syms]
    items["tickers"] = [[t for t, p in pats.items() if p.search(b)] for b in blobs]
    return items, updates, runs, timing, briefs, src_health


items, updates, runs, timing, briefs, src_health = load()


@st.cache_data(ttl=30, show_spinner=False)
def load_tax_meta():
    """Type and key dates of Federal Register tax documents (saved by the scan; nothing is downloaded here)."""
    con = connect()
    try:
        return TAXM.load(con)
    finally:
        con.close()


def _num(v):
    return None if v is None or pd.isna(v) else int(v)


# ---------------- sidebar: filters ----------------
default_start = date.today() - timedelta(days=30)
_jump = st.session_state.pop("_jump_to_source", None)
if isinstance(_jump, dict) and _jump.get("name"):
    _target_tab = "Research" if _jump.get("type") == "research" else "News"
    st.session_state["nav_tab"] = _target_tab
    _kept = dict(st.session_state.get("_filters_kept") or {})
    _kept.update({"f_cats": [], "f_srcs": [_jump["name"]], "f_sect": [], "f_mytick": "",
                  "f_watch": [], "f_watch_any": False,
                  "f_dates": (default_start, date.today()), "f_min": 1, "f_skipped": False})
    st.session_state["_filters_kept"] = _kept
    st.session_state["q_head"] = ""
    st.session_state["_filters_hidden"] = True

_cat_opts = sorted(items["category"].dropna().unique())
_extra_srcs = set(st.session_state.get("_filters_kept", {}).get("f_srcs") or []) | set(st.session_state.get("f_srcs") or [])
_src_opts = sorted(set(items["source"].dropna().unique()) | _extra_srcs)
if st.session_state.get("_toast"):
    st.toast(st.session_state.pop("_toast"))
GP.load_prefs({"f_sort": ["Newest first", "Highest impact"], "f_cats": _cat_opts, "f_sect": SECT.NAMES,
               "f_min": [1, 2, 3, 4, 5]})

# The tabs are created further down (key "nav_tab", on_change="rerun"), so the tab chosen on the previous run
# is already in session state here. On the About, Sources and Search tabs the filters do nothing, so the
# sidebar shows only the scan note and the signed-in status / Sign out there.
TAB_NAMES = ["Today", "News", "Research", "Sources", "Stories", "Search", "Prediction check",
                                             "About"] + (["Admin"] if ADMIN else [])
NO_FILTER_TABS = {"About", "Sources", "Search"}
_nav = st.session_state.get("nav_tab") or TAB_NAMES[0]
SHOW_FILTERS = _nav not in NO_FILTER_TABS

# Streamlit forgets the value of a widget that is not drawn on a run. While the filters are hidden, their values
# are kept here and put back before the widgets are drawn again, so filters survive a visit to About etc.
FILTER_DEFAULTS = {"f_sort": "Newest first", "f_cats": [], "f_srcs": [], "f_sect": [], "f_mytick": "", "f_watch": [],
                   "f_watch_any": False, "f_dates": None, "f_min": 1, "f_group": True, "f_skipped": False,
                   "f_charts": True, "f_per": 50}
if SHOW_FILTERS and st.session_state.get("_filters_hidden"):
    for _k, _v in st.session_state.get("_filters_kept", {}).items():
        st.session_state[_k] = _v
st.session_state["_filters_hidden"] = not SHOW_FILTERS


def _fv(key):
    """Current value of a filter: from its widget, or from the kept copy while the filters are hidden."""
    if SHOW_FILTERS:
        return st.session_state.get(key, FILTER_DEFAULTS[key])
    return st.session_state.get("_filters_kept", {}).get(key, st.session_state.get(key, FILTER_DEFAULTS[key]))


tick_opts = list(watch_pattern().keys())
with st.sidebar:
  if SHOW_FILTERS:
    st.header("Filters")
    sort_by = st.radio("Sort by", ["Newest first", "Highest impact"], horizontal=True, key="f_sort")
    cats = st.multiselect("Category", _cat_opts, key="f_cats")
    srcs = st.multiselect("Source", _src_opts, key="f_srcs")
    sect = st.multiselect("Market sector", SECT.NAMES, key="f_sect",
                          help="Sectors the AI said are most affected (older analyses: guessed from its text).")
    st.text_input("My tickers", key="f_mytick", placeholder="e.g. NVDA, XLE, GC=F",
                  help="Only show items that mention any of these tickers. Saved in this browser with Save filters.")
    if tick_opts:
        watch = st.multiselect("My watchlist", tick_opts, key="f_watch",
                               help="Items that mention these tickers or company names."
                                    + (" Edit the list in settings.yaml." if ADMIN else ""))
        watch_any = st.checkbox("Only items mentioning any watchlist stock", key="f_watch_any")
    else:
        watch, watch_any = [], False
        if ADMIN:
            st.caption("Add stocks to `watchlist:` in settings.yaml to filter by your tickers.")
    dr = st.date_input("Published between", (default_start, date.today()), key="f_dates")
    min_score = st.slider("Minimum impact score", 1, 5, 1, key="f_min")
    group = st.checkbox("Group repeat stories into one card", value=True, key="f_group")
    show_skipped = st.checkbox("Show skipped items", value=False, key="f_skipped",
                               help="Items the relevance screen kept away from the AI (opinion, sponsored, "
                                    "podcasts...)." + (" Rules are in settings.yaml." if ADMIN else ""))
    show_price_charts = st.checkbox("Show 5-day price charts", value=True, disabled=not CHARTS_ON, key="f_charts",
                                    help="Small charts for the stocks, ETFs and commodities an article mentions. "
                                         "Prices come from Yahoo Finance"
                                         + (" and are not saved to GitHub. Turn off for good with "
                                            "charts: enabled: false in settings.yaml." if ADMIN else ".")) and CHARTS_ON
    if ADMIN and show_price_charts and st.button("Refresh prices", width="stretch",
                                                 help="Download the latest prices now instead of waiting for the hourly refresh."):
        auth.require_admin()
        con = connect()
        con.execute("UPDATE quote_cache SET fetched_at=0 WHERE status != 'invalid'")
        con.commit()
        con.close()
        st.rerun()
    per_page = st.select_slider("Items to show", [10, 25, 50, 100, 200], value=50, key="f_per")
    c_sv, c_cl = st.columns(2)
    if c_sv.button("Save filters", width="stretch", key="save_prefs",
                   help="Remembers sort, category, sector, tickers and minimum score in this browser."):
        GP.save_prefs()
        st.session_state["_toast"] = "Filters saved in this browser."
        st.rerun()                       # the next draw writes the cookie
    if st.session_state.get("_prefs_saved") and c_cl.button("Clear saved", width="stretch", key="clear_prefs"):
        GP.clear_prefs()
        st.rerun()
    st.session_state["_filters_kept"] = {k: st.session_state[k] for k in FILTER_DEFAULTS if k in st.session_state}
  else:
    sort_by = _fv("f_sort")
    cats = [c for c in _fv("f_cats") if c in _cat_opts]
    srcs = [c for c in _fv("f_srcs") if c in _src_opts]
    sect = _fv("f_sect")
    watch = [w for w in _fv("f_watch") if w in tick_opts] if tick_opts else []
    watch_any = bool(_fv("f_watch_any")) if tick_opts else False
    dr = _fv("f_dates") or (default_start, date.today())
    min_score = _fv("f_min")
    group = _fv("f_group")
    show_skipped = _fv("f_skipped")
    show_price_charts = bool(_fv("f_charts")) and CHARTS_ON
    per_page = _fv("f_per")
    st.caption("The filters are on the " + ", ".join(t for t in TAB_NAMES if t not in NO_FILTER_TABS and t != "Admin")
               + " tabs.")
  if len(timing):
    t = timing.iloc[0]
    st.caption(f"Last scan took {fmt_duration(t['duration_sec'])} "
               f"({int(t['feeds_checked'])} feeds, {int(t['items_analyzed'])} items analyzed).")
  if auth.enabled():
    st.caption("Signed in as " + ("admin" if ADMIN else "guest (read-only)"))
    if st.button("Sign out", width="stretch", key="logout_side"):
        auth.logout()
        st.rerun()

# ---------------- toolbar: search pill + run scan ----------------
try:
    _tb = st.container(key="toolbar")
except TypeError:                                    # older Streamlit: no keyed containers
    _tb = st.container()
with _tb:
    c_search, c_meta, c_scan = st.columns([3, 4, 1.3], vertical_alignment="center")
query = c_search.text_input("Search headlines", key="q_head", placeholder="Search headlines",
                            label_visibility="collapsed",
                            help="Filters the headlines below. For full text search of every stored article use the Search tab.")
if len(runs):
    r = runs.iloc[0]
    c_meta.markdown(f'<div class="scanmeta">Last scan {local(r["finished_at"])} &middot; {int(r["new_items"])} new items &middot; '
                    f'{int(r["updates"])} story updates &middot; {len(items)} stored</div>', unsafe_allow_html=True)
else:
    c_meta.markdown('<div class="scanmeta">No scans yet.' + (' Click Run scan.' if ADMIN else '') + '</div>',
                    unsafe_allow_html=True)
if GUEST:
    if c_scan.button("Sign out", width="stretch", key="logout_top"):
        auth.logout()
        st.rerun()
elif c_scan.button("Run scan", type="primary", width="stretch", key="run_scan"):
    auth.require_admin()
    with st.spinner("Scanning feeds and analysing. This can take a few minutes."):
        try:
            proc = subprocess.run([sys.executable, str(APP_DIR / "scan.py")],
                                  cwd=APP_DIR, capture_output=True, text=True, timeout=90 * 60)
            ok, out = proc.returncode == 0, proc.stdout + proc.stderr
        except subprocess.TimeoutExpired as e:
            ok, out = False, f"{e.stdout or ''}\nThe scan was stopped after 90 minutes."
    st.cache_data.clear()
    st.session_state["scan_ok"] = ok
    st.session_state["scan_log"] = ui.clean(str(out)[-5000:])
    st.rerun()
if ADMIN and "scan_log" in st.session_state:
    if st.session_state["scan_ok"]:
        st.success("Scan finished.")
    else:
        st.error("Scan had a problem. See the log below and the README troubleshooting section.")
    with st.expander("Last scan log"):
        st.code(st.session_state["scan_log"])

if not has_api_key() or (len(runs) and int(runs.iloc[0]["demo"])):
    if ADMIN:
        st.markdown('<div class="notice amber"><b>Demo mode, no API key.</b> Analyses below are placeholder text. '
                    'Add your API key to the <code>.env</code> file (on Fly.io: the API_KEY secret) for real AI '
                    'analysis (see README).</div>', unsafe_allow_html=True)
    else:
        st.markdown('<div class="notice amber"><b>Demo mode.</b> Analyses below are placeholder text.</div>',
                    unsafe_allow_html=True)
if ADMIN:
    try:
        _bs = budget.status()
        if _bs["over"]:
            st.markdown('<div class="notice amber"><b>AI spending cap reached: analysis is paused.</b> Scans still save '
                        'new articles. Raise the cap or allow one scan over it in Admin, Settings.</div>',
                        unsafe_allow_html=True)
        elif _bs["monthly_cap"] and _bs["month_pct"] >= 0.8:
            st.markdown(f'<div class="notice"><b>AI spending is at {_bs["month_pct"] * 100:.0f}% of the monthly cap</b> '
                        f'(${_bs["month"]:.2f} of ${_bs["monthly_cap"]:.2f}).</div>', unsafe_allow_html=True)
    except Exception as e:
        print(f"(budget status unavailable: {e})")
bad_feeds = src_health[src_health["status"].isin(["failing", "stale"])] if len(src_health) else src_health
if ADMIN and len(bad_feeds):
    _verb = "needs" if len(bad_feeds) == 1 else "need"
    st.markdown(f'<div class="notice"><b>{len(bad_feeds)} {_plural(len(bad_feeds), "feed")} {_verb} attention</b> (failing or gone quiet). '
                'See Admin, Source health.</div>', unsafe_allow_html=True)

# ---------------- filtering ----------------
df = items.copy()
df["pub_local"] = pd.to_datetime(df["published"], utc=True, errors="coerce").dt.tz_convert(None)
if not show_skipped:
    df = df[df["screened_out"] == 0]
if cats:
    df = df[df["category"].isin(cats)]
if srcs:
    df = df[df["source"].isin(srcs)]
if sect:
    df = df[df["sectors"].map(lambda s: any(x in s for x in sect)).astype(bool)]
if watch:
    df = df[df["tickers"].map(lambda s: any(x in s for x in watch)).astype(bool)]
elif watch_any:
    df = df[df["tickers"].map(bool).astype(bool)]
_mine = GP.my_tickers()
if _mine:
    _pat = re.compile("|".join(r"(?<![A-Za-z0-9])\$?" + re.escape(t) + r"(?![A-Za-z0-9])" for t in _mine))
    _blob = (df["title"].fillna("") + " " + df["text"].fillna("") + " " + df["summary"].fillna("") + " "
             + df["ai_symbols"].astype(str).fillna(""))
    df = df[_blob.map(lambda b: bool(_pat.search(b))).astype(bool)]   # astype: an empty page stays a table
if isinstance(dr, (list, tuple)) and len(dr) == 2:
    start, end = pd.Timestamp(dr[0]), pd.Timestamp(dr[1]) + pd.Timedelta(days=1)
    # keep undated/future-dated items (e.g. upcoming events) visible
    df = df[(df["pub_local"] >= start) & (df["pub_local"] < end) | (df["pub_local"] >= end)]
if min_score > 1:
    df = df[df["impact_score"].fillna(0) >= min_score]
if query:
    df = df[df["title"].str.contains(query, case=False, na=False, regex=False)]


def _short(vals, n=2):
    vals = [str(v) for v in vals]
    return ", ".join(vals[:n]) + (f" +{len(vals) - n}" if len(vals) > n else "")


# Filters that hide items, in words. On a phone the sidebar is folded away, so without this line a saved
# filter (e.g. My tickers) silently empties a tab.
active_filters = []
if cats:
    active_filters.append("Category: " + _short(cats))
if srcs:
    active_filters.append("Source: " + _short(srcs))
if sect:
    active_filters.append("Sector: " + _short(sect))
if watch:
    active_filters.append("Watchlist: " + _short(watch))
elif watch_any:
    active_filters.append("Only watchlist stocks")
if _mine:
    active_filters.append("My tickers: " + _short(_mine, 3))
if isinstance(dr, (list, tuple)) and len(dr) == 2 and dr[0] > default_start:   # the start is what narrows it
    active_filters.append(f"Published since {dr[0].strftime('%b')} {dr[0].day}")
if min_score > 1:
    active_filters.append(f"Impact {min_score}+")
if query:
    active_filters.append(f'Headline contains "{query[:30]}"')


def _clear_filters():
    """Button callback (runs before the rerun, so it may set the filter widgets' values)."""
    reset = {"f_cats": [], "f_srcs": [], "f_sect": [], "f_mytick": "", "f_watch": [], "f_watch_any": False,
             "f_dates": (default_start, date.today()), "f_min": 1}
    for k, v in reset.items():
        st.session_state[k] = v
    st.session_state["q_head"] = ""
    st.session_state.setdefault("_filters_kept", {}).update(reset)


if SHOW_FILTERS and active_filters:
    with st.container(key="filters_on"):
        c_f1, c_f2 = st.columns([5, 1], vertical_alignment="center")
        c_f1.markdown('<div class="notice"><b>Filters on:</b> '
                      + " &middot; ".join(ui.esc(f) for f in active_filters) + '</div>', unsafe_allow_html=True)
        c_f2.button("Clear filters", key="clear_filters", on_click=_clear_filters, width="stretch")

# All members of each repeat-story group (so a card can list every outlet, even filtered-out ones).
# Built by link_others() the first time a story card needs it, so tabs without story cards skip this work.
cluster_members = None


def collapse(frame):
    """One row per repeat-story group (the analysed original first), sorted as chosen."""
    if frame.empty:
        return frame
    if group:
        frame = frame.assign(_orig=frame["shared_from"].isna() & frame["summary"].notna())
        frame = (frame.sort_values(["_orig", "published"], ascending=[False, True])
                 .drop_duplicates("cluster", keep="first"))
    if sort_by == "Highest impact":
        return frame.sort_values(["impact_score", "published"], ascending=[False, False], na_position="last")
    return frame.sort_values("published", ascending=False)


def mark_for_analysis(item_id):
    auth.require_admin()
    con = connect()
    con.execute("UPDATE items SET screened_out=0, screen_reason=NULL WHERE id=?", (int(item_id),))
    con.commit()
    con.close()
    st.cache_data.clear()


def symbols_for(row):
    """Yahoo symbols this article refers to: the list saved with the analysis, or (older items,
    analysed before this feature) worked out from the text already stored. No AI call."""
    if pd.isna(row.get("summary")) or row.get("screened_out"):
        return []
    raw = row.get("ai_symbols")
    if raw is not None and not (isinstance(raw, float) and pd.isna(raw)):
        return TICK.normalise(raw)
    primary = " ".join(str(row.get(k) or "") for k in ("title", "summary", "key_finding", "market_sectors", "market_notes"))
    body = " ".join(str(row.get(k) or "") for k in ("text", "industries", "global_economy"))
    return TICK.detect(primary, body)


def load_quotes(symbols):
    """Prices for a tuple of symbols, from the database copy (about 1 hour old at most) or, when it
    is older, downloaded again in one batch (quotes.py). Any failure just means no charts."""
    try:
        con = connect()
        try:
            # guests only ever read the saved prices (no downloads); the server refreshes them hourly
            return QUOTES.get_quotes(con, list(symbols), allow_fetch=ADMIN)
        finally:
            con.close()
    except Exception as e:
        print(f"(price charts unavailable: {e})")
        return {}


def link_others(row):
    """Other outlets that carried the same story (for the 'Also reported by' line)."""
    global cluster_members
    if cluster_members is None:
        cluster_members = {k: g for k, g in items.groupby("cluster")} if group else {}
    members = cluster_members.get(row["cluster"]) if group else None
    if members is None or len(members) <= 1:
        return []
    others = members[members["id"] != row["id"]].sort_values("published")
    return [{"source": o.source, "link": o.link} for o in others.itertuples()]


def card_data(row):
    d = row.to_dict()
    d["symbols"] = row.get("symbols") or []
    return d


def render_cards(frame, kind="news"):
    """Turn rows into HTML cards (analysed or waiting for analysis); skipped items are listed separately."""
    cards = []
    n_show = max(1, int(S.get("charts.max_per_card", 3) or 3))
    for _, row in frame.iterrows():
        d = card_data(row)
        have = [(s, quotes_map[s]) for s in d["symbols"] if s in quotes_map] if show_price_charts else []
        fn = ui.idea_card if kind == "research" else ui.news_card
        cards.append(fn(d, have, link_others(row), local, n_show))
    return cards


def skipped_rows(frame, key):
    """Items the screen kept from the AI: plain rows with a button to analyse them next scan."""
    for _, row in frame.iterrows():
        c1, c2 = st.columns([5, 1.4], vertical_alignment="center")
        c1.markdown(f'<div class="skip"><span class="bdg gray">Skipped</span> '
                    f'<a href="{ui.href(row["link"])}" target="_blank" rel="noopener"><b>{ui.esc(row["title"])}</b></a>'
                    f'<div class="mut sm">{ui.esc(row["source"])} &middot; {ui.esc(ui.ago(row["published"]))}'
                    f' &middot; {ui.esc(row["screen_reason"] or "")}</div></div>', unsafe_allow_html=True)
        if ADMIN and c2.button("Analyse next scan", key=f"an{key}{row['id']}"):
            mark_for_analysis(row["id"])
            st.rerun()


# ---------------- main tabs ----------------
news = collapse(df[df["type"] == "news"])
research = collapse(df[df["type"] == "research"])


# Price charts: work out the symbols for the cards on screen, then download them in ONE batch
def add_symbols(frame):
    shown = frame.head(per_page)
    syms = [symbols_for(r) for r in shown.to_dict("records")] if show_price_charts else []
    return frame.assign(symbols=syms + [[] for _ in range(len(frame) - len(syms))])


CARD_TABS = {"Today", "News", "Research"}            # the tabs that draw price charts
_charts_needed = show_price_charts and _nav in CARD_TABS
if _charts_needed:
    news, research = add_symbols(news), add_symbols(research)
else:
    news, research = news.assign(symbols=[[] for _ in range(len(news))]), \
        research.assign(symbols=[[] for _ in range(len(research))])
quotes_map = {}
wanted = sorted({s for frame in (news, research) for lst in frame["symbols"].head(per_page) for s in lst})
if wanted:
    with st.spinner(f"Loading prices for {len(wanted)} symbols"):
        quotes_map = load_quotes(tuple(wanted))
GP.shared_story(items, local)                         # ?story=ID links open that story here
# key + on_change="rerun": Streamlit reruns when a tab is clicked and reports which tab is open, so the
# sidebar (drawn above) knows whether to show the filters, and _open() skips the closed tabs' code.
T = dict(zip(TAB_NAMES, st.tabs(TAB_NAMES, key="nav_tab", on_change="rerun")))


def _open(name):
    """True for the tab that is showing. Streamlit only reports this because the tabs have a key and
    on_change="rerun"; the other tabs' code is skipped, so a click only computes what is on screen."""
    o = getattr(T[name], "open", None)
    return True if o is None else bool(o)


@st.cache_data(ttl=120, show_spinner=False)
def load_calendar():
    """Upcoming events and just-released ones (database only; the scan downloads the calendar)."""
    import econcal
    tmeta = load_tax_meta()
    con = connect()
    try:
        tax_rows = []
        for r in con.execute("SELECT title, link FROM items WHERE category=? AND published >= ?",
                             (TAXM.TAX_CATEGORY, (datetime.now(timezone.utc) - timedelta(days=400)).strftime("%Y-%m-%d"))):
            m = tmeta.get(TAXM.doc_number(r["link"]) or "")
            if m:
                tax_rows.append({"title": r["title"], "link": r["link"], "effective_on": m.get("effective_on"),
                                 "comments_close_on": m.get("comments_close_on")})
        return econcal.upcoming(con, tax_rows=tax_rows), econcal.just_released(con)
    finally:
        con.close()


if _open("Today"):
    with T["Today"]:
        try:
            _con = connect()
            _movers = GP.top_movers(_con, collapse(df[df["type"] == "news"]), symbols_for) if CHARTS_ON else []
            _con.close()
        except Exception as e:
            print(f"(top movers unavailable: {e})")
            _movers = []
        try:
            _up, _rel = load_calendar()
            _cal = ui.calendar_html(_up, _rel, datetime.now(ZoneInfo("America/New_York")).date(),
                                    "Nothing loaded yet: the calendar fills in after the next scan."
                                    + (" Data releases need the FRED_API_KEY secret; earnings dates need the optional "
                                       "FINNHUB_API_KEY." if ADMIN else ""))
        except Exception as e:
            print(f"(calendar unavailable: {e})")
            _cal = ""
        def _refresh_calendar_button():
            if ADMIN and st.button("Refresh calendar now", key="cal_refresh",
                                   help="Download the release calendar, Treasury auctions and earnings dates now."):
                auth.require_admin()
                import econcal
                _con = connect()
                with st.spinner("Downloading the calendar"):
                    _note_cal = econcal.refresh(_con)
                _con.close()
                st.cache_data.clear()
                st.session_state["_toast"] = _note_cal
                st.rerun()

        def _write_briefing_button():
            if ADMIN and st.button("Write today's briefing now", key="today_write_briefing", width="stretch"):
                auth.require_admin()
                with st.spinner("Writing the briefing"):
                    try:
                        proc = subprocess.run([sys.executable, str(APP_DIR / "briefing.py"), "--force"],
                                              cwd=APP_DIR, capture_output=True, text=True, timeout=15 * 60)
                        ok, out = proc.returncode == 0, proc.stdout + proc.stderr
                    except subprocess.TimeoutExpired:
                        ok, out = False, "Writing the briefing took more than 15 minutes and was stopped."
                st.cache_data.clear()
                if not ok:
                    st.error(ui.clean(out[-2000:]))
                else:
                    st.rerun()

        GP.render_today(briefs, news, _movers, lambda fr: render_cards(add_symbols(fr)), local, _cal,
                        _refresh_calendar_button, _write_briefing_button if ADMIN else None)

if _open("About"):
    with T["About"]:
        GP.render_about()

if _open("News"):
    with T["News"]:
        # ---------------- story updates (top of page) ----------------
        recent_updates = updates[pd.to_datetime(updates["created_at"], utc=True, errors="coerce")
                                 >= pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=7)]
        unseen = int((recent_updates["seen"] == 0).sum()) if len(recent_updates) else 0
        note = f"{len(recent_updates)} {_plural(len(recent_updates), 'change')} in the last 7 days" + (f", {unseen} new" if unseen else "")
        if not len(recent_updates):
            st.markdown('<div class="quiet">No story updates in the last 7 days. Edited articles and follow-ups appear here.</div>',
                        unsafe_allow_html=True)
        else:
            st.markdown(ui.section("Story updates", note), unsafe_allow_html=True)
            st.markdown(ui.grid([ui.update_card(u.to_dict(), local) for _, u in recent_updates.head(3).iterrows()]),
                        unsafe_allow_html=True)
            rest = recent_updates.iloc[3:30]
            c1, c2 = st.columns([3, 1], vertical_alignment="center")
            if len(rest):
                with c1.expander(f"Show {len(rest)} more story {_plural(len(rest), 'update')}"):
                    st.markdown(ui.grid([ui.update_card(u.to_dict(), local) for _, u in rest.iterrows()]),
                                unsafe_allow_html=True)
            if ADMIN and unseen and c2.button("Mark all as seen", width="stretch"):
                auth.require_admin()
                con = connect()
                con.execute("UPDATE story_updates SET seen=1")
                con.commit()
                st.cache_data.clear()
                st.rerun()
        live = news[news["screened_out"] == 0].head(per_page)
        if news.empty:
            st.write("No news items match your filters.")
        top_n = live.head(6)
        st.markdown(ui.section("Top stories", f"{len(live)} shown") + ui.grid(render_cards(top_n)), unsafe_allow_html=True)
        ideas = research[research["screened_out"] == 0].head(3)
        if len(ideas):
            st.markdown(ui.section("Research", "newest reports and papers") + ui.grid(render_cards(ideas, "research")),
                        unsafe_allow_html=True)
        more = live.iloc[6:]
        if len(more):
            st.markdown(ui.section("Latest news") + ui.grid(render_cards(more)), unsafe_allow_html=True)
        sk = news[news["screened_out"] == 1].head(per_page)
        if len(sk):
            st.markdown(ui.section("Skipped by the relevance screen"), unsafe_allow_html=True)
            skipped_rows(sk, "n")

if _open("Research"):
    with T["Research"]:
        _rtabs = st.tabs(["All research", "Tax"])
        with _rtabs[0]:
            st.caption("New reports, working papers and policy briefs from research centres and think tanks.")
            live_r = research[research["screened_out"] == 0].head(per_page)
            if research.empty:
                st.write("No research items match your filters.")
            st.markdown(ui.section("Research", f"{len(live_r)} shown") + ui.grid(render_cards(live_r, "research")),
                        unsafe_allow_html=True)
            sk = research[research["screened_out"] == 1].head(per_page)
            if len(sk):
                st.markdown(ui.section("Skipped by the relevance screen"), unsafe_allow_html=True)
                skipped_rows(sk, "r")
        with _rtabs[1]:
            st.caption("Tax code and tax policy: Federal Register documents from the IRS and Treasury. Stage and key "
                       "dates come from the Federal Register (no AI).")
            _today = date.today()
            _tmeta = load_tax_meta()

            def _tax_stage(link):
                return TAXM.stage(link, _tmeta.get(TAXM.doc_number(link) or "", {}).get("doc_type"))

            # strip: everything that takes effect in the next 90 days (all stored tax items, not just the filtered ones)
            _up = []
            for _r in items[items["category"] == TAXM.TAX_CATEGORY].to_dict("records"):
                _m = _tmeta.get(TAXM.doc_number(_r["link"]) or "")
                if _m and _m.get("effective_on"):
                    _up.append({"title": _r["title"], "link": _r["link"], "effective_on": _m["effective_on"],
                                "stage": _tax_stage(_r["link"])})
            st.markdown(ui.tax_strip(TAXM.upcoming(_up, _today, 90), 90), unsafe_allow_html=True)

            tax = collapse(df[(df["category"] == TAXM.TAX_CATEGORY) & (df["screened_out"] == 0)]).head(per_page)
            if tax.empty:
                st.write("No tax items match your filters.")
            _cards = []
            for _, _row in tax.iterrows():
                _m = _tmeta.get(TAXM.doc_number(_row["link"]) or "", {})
                _cards.append(ui.tax_card(card_data(_row), _tax_stage(_row["link"]), _m, local, _today))
            st.markdown(ui.section("Tax", f"{len(tax)} shown") + ui.tax_list(_cards), unsafe_allow_html=True)

if _open("Sources"):
    with T["Sources"]:
        import sources_map
        sources_map.render()

if _open("Stories"):
    with T["Stories"]:
        multi = df[df["story_size"] > 1].sort_values("published", ascending=False)
        if multi.empty:
            _hidden = items[(items["story_size"] > 1) & (items["screened_out"] == 0)]["story_id"].nunique()
            if _hidden and active_filters:
                st.markdown(f'<div class="notice amber"><b>{_hidden} developing '
                            f'{"story is" if _hidden == 1 else "stories are"} hidden by your filters.</b> '
                            'Tap Clear filters above to see them.</div>', unsafe_allow_html=True)
            else:
                st.write("No developing stories yet. A story appears when two or more articles cover the same topic.")
        cards = []
        for sid, grp in multi.groupby("story_id", sort=False):
            rows = "".join(f'<div class="sm" style="margin-top:6px"><span class="mut">{ui.esc(local(r["published"]))}</span> &middot; '
                           f'<b>{ui.esc(r["source"])}</b> &middot; <a href="{ui.href(r["link"])}" target="_blank" rel="noopener">{ui.esc(r["title"])}</a></div>'
                           for _, r in grp.iterrows())
            cards.append(ui.one_line(f'<article class="card"><div class="flags" style="margin:0 0 6px"><span class="bdg blue">{len(grp)} items</span>'
                                     f'<a class="bdg chip" href="{GP.story_link(sid)}" target="_self" title="Link to this story; '
                                     f'anyone you share it with signs in first">Share link</a></div>'
                                     f'<div class="hl">{ui.esc(grp.iloc[-1]["title"])}</div>{rows}</article>'))
        if cards:
            st.markdown(ui.section("Developing stories") + ui.grid(cards), unsafe_allow_html=True)

if _open("Search"):
    with T["Search"]:
        st.caption("Searches the full text of every article ever stored (including skipped ones). "
                   "Use several words to narrow it down, or \"double quotes\" for an exact phrase.")
        q = st.text_input("Search all stored articles", key="fts", placeholder="Search all stored articles")
        if q.strip():
            con = connect()
            fts = con.execute("SELECT 1 FROM sqlite_master WHERE name='items_fts'").fetchone() is not None
            phrases = re.findall(r'"([^"]+)"', q)
            words = re.findall(r"[\w'\-]+", re.sub(r'"[^"]*"', " ", q))
            res = None
            if fts and (phrases or words):
                expr = " AND ".join([f'"{p.replace(chr(34), "")}"' for p in phrases] + [f'"{w}"' for w in words])
                try:
                    res = pd.read_sql_query(
                        """SELECT i.id, i.title, i.source, i.link, i.published, a.impact_score,
                                  snippet(items_fts, 1, '[[', ']]', ' ... ', 20) AS snippet
                           FROM items_fts JOIN items i ON i.id = items_fts.rowid
                           LEFT JOIN analyses a ON a.item_id = i.id
                           WHERE items_fts MATCH ? ORDER BY rank LIMIT 200""", con, params=(expr,))
                except Exception:
                    res = None
            if res is None:   # no full-text index on this computer: plain (slower) search
                terms = phrases + words or [q.strip()]
                where = " AND ".join([r"(i.title LIKE ? ESCAPE '\' OR i.content LIKE ? ESCAPE '\')"] * len(terms))
                _like = [re.sub(r"([%_\\])", r"\\\1", t) for t in terms]      # % and _ are literal characters
                params = [x for t in _like for x in (f"%{t}%", f"%{t}%")]
                res = pd.read_sql_query(
                    f"""SELECT i.id, i.title, i.source, i.link, i.published, a.impact_score,
                               substr(coalesce(i.content, i.feed_summary, ''), 1, 200) AS snippet
                        FROM items i LEFT JOIN analyses a ON a.item_id = i.id
                        WHERE {where} ORDER BY i.published DESC LIMIT 200""", con, params=params)
            con.close()
            st.write(f"{len(res)} {_plural(len(res), 'result')}" + (" (showing the first 200)" if len(res) == 200 else ""))
            cards = []
            for r in res.itertuples():
                snip = ui.esc(re.sub(r"\s+", " ", str(r.snippet or ""))).replace("[[", "<mark>").replace("]]", "</mark>")
                imp = ui.impact(r.impact_score) if pd.notna(r.impact_score) else ""
                cards.append(ui.one_line(
                    f'<article class="card"><div class="meta">{ui.esc(r.source)} &middot; {ui.esc(ui.ago(r.published))}</div>'
                    f'<a class="hl" href="{ui.href(r.link)}" target="_blank" rel="noopener">{ui.esc(r.title)}</a>'
                    f'<div class="sum">{snip}</div><div class="flags">{imp}</div></article>'))
            st.markdown(ui.grid(cards), unsafe_allow_html=True)

@st.cache_data(ttl=600, show_spinner=False)
def load_event_study(include_demo):
    import predict
    con = connect()
    try:
        return predict.event_study(con, include_demo=include_demo)
    finally:
        con.close()


def _pct(v, signed=True):
    return "" if v is None or pd.isna(v) else (f"{100 * v:+.2f}%" if signed else f"{100 * v:.2f}%")


def render_event_study(include_demo):
    """Prediction check, Stock reactions: how the stocks the AI named moved versus the market after each article."""
    st.caption("For every stock, ETF or commodity the AI named, the **abnormal return** is how much it beat or lagged "
               "the whole market (SPY) over the 1, 3 and 5 trading days after the article, starting from the last close "
               "before it came out (after 4 PM Eastern counts as the next day). Each symbol is counted once per day.")
    es = load_event_study(include_demo)
    s = es["summary"]
    if not es["rows"]:
        st.info("No events yet. They appear once analysed articles name stocks, ETFs or commodities.")
        return
    if not s["measured"]:
        st.info(f"{s['events']} events found, waiting for prices: the scan downloads them once a day, and each event "
                "needs a few trading days after publication.")
        return
    m = st.columns(4)
    m[0].metric("Events measured", f"{s['measured']}", help=f"{s['events']} events in total; the rest are too recent "
                                                           "or have no price data yet")
    m[1].metric("3-day move vs market", _pct(s["mean_abs_ar3"], signed=False),
                help="Average size of the abnormal return, up or down")
    m[2].metric("Direction right, 5 days", f"{100 * s['hit_rate']:.0f}%" if s["hit_rate"] is not None else "-",
                help=f"{s['hits']} of {s['calls']} positive or negative calls were followed by an abnormal move "
                     "the same way (50% = a coin flip)")
    m[3].metric("Move in the AI's direction", _pct(s["mean_signed_ar5"]),
                help="5-day abnormal return, counted as positive when it went the way the AI said")
    t = s["t_stat"]
    if t is None:
        st.caption("Not enough directional calls yet for a significance test (needs 3 or more).")
    else:
        verdict = ("statistically significant (|t| > 2)" if abs(t) > 2 else
                   "not yet distinguishable from zero (|t| below 2)")
        st.caption(f"t-statistic of the directional move: **{t:.2f}**, {verdict}, across {s['calls']} calls.")

    st.markdown("**Do higher impact scores come before bigger moves?** Average size of the 3-day abnormal return "
                "by the AI's impact score:")
    by = pd.DataFrame(es["by_score"])
    chart = by[by["events"] > 0].assign(**{"Average move (%)": lambda d: d["mean_abs_ar3"] * 100})
    if len(chart):
        st.bar_chart(chart.set_index("score")[["Average move (%)"]], x_label="Impact score",
                     y_label="Average 3-day move vs market (%)")
    st.dataframe(pd.DataFrame({"Impact score": by["score"], "Events": by["events"],
                               "Average move": by["mean_abs_ar3"].map(lambda v: _pct(v, False)),
                               "Median move": by["median_abs_ar3"].map(lambda v: _pct(v, False))}),
                 hide_index=True, width="stretch")

    if es["by_source"]:
        st.markdown("**Which sources come before the biggest moves?** (3 or more measured events)")
        src = pd.DataFrame(es["by_source"])
        st.dataframe(pd.DataFrame({"Source": src["source"], "Events": src["events"],
                                   "Average 3-day move": src["mean_abs_ar3"].map(lambda v: _pct(v, False)),
                                   "Direction right": src["hit_rate"].map(
                                       lambda v: "" if v is None or pd.isna(v) else f"{100 * v:.0f}%")}),
                     hide_index=True, width="stretch")

    rows = pd.DataFrame(es["rows"]).sort_values("published", ascending=False).head(300)
    st.markdown("**Every event** (newest first)")
    st.dataframe(pd.DataFrame({
        "Published": rows["published"].map(local), "Symbol": rows["symbol"], "Headline": rows["title"],
        "Source": rows["source"], "Score": rows["score"], "AI call": rows["call"],
        "1 day": rows["ar1"].map(_pct), "3 days": rows["ar3"].map(_pct), "5 days": rows["ar5"].map(_pct),
        "Result": rows["hit"].map(lambda h: "" if h is None or (isinstance(h, float) and pd.isna(h))
                                  else ("right" if bool(h) else "wrong")),
        "Link": rows["link"]}),
        hide_index=True, width="stretch",
        column_config={"Link": st.column_config.LinkColumn("Link", display_text="open")})
    st.caption("A rough test: the AI gives one market direction per article, not per stock, and other news moves "
               "prices too. Abnormal return = stock return minus SPY return over the same days.")


if _open("Prediction check"):
    with T["Prediction check"]:
        c1, c2 = st.columns([1, 1], vertical_alignment="center")
        if ADMIN and c1.button("Update prices now"):
            auth.require_admin()
            import predict
            con = connect()
            with st.spinner("Downloading daily prices (SPY, sector ETFs and the stocks the AI named)"):
                note = predict.refresh_prices(con, force=True)
            con.close()
            st.cache_data.clear()
            st.success(note)
        incl_demo = c2.checkbox("Include demo analyses (testing only)", value=False) if ADMIN else False
        _ptabs = st.tabs(["Stock reactions", "Sector calls"])
        with _ptabs[0]:
            render_event_study(incl_demo)
        with _ptabs[1]:
            st.caption("Did past calls come true? For items scored "
                       f"{S.get('prediction_check.min_score', 3)}+ with a positive or negative market call, we compare "
                       "each named sector's ETF with the whole market (SPY) 1 week and 1 month after publication. "
                       "**Hit** = the sector beat the market after a positive call, or lagged it after a negative one. "
                       "A rough first check: one direction per article, and many other things move markets too.")
            import predict
            con = connect()
            res = pd.DataFrame(predict.evaluate(con, include_demo=incl_demo))
            n_prices = con.execute("SELECT COUNT(*) FROM prices").fetchone()[0]
            con.close()
            if n_prices == 0:
                st.info("No price data yet. " + ("Click **Update prices now** (the scan also updates prices once a day)."
                                                  if ADMIN else "The scan updates prices once a day."))
            elif res.empty:
                st.info("No eligible calls yet. They appear once real (non-demo) analyses with a positive or negative "
                        "call and impact score of 3+ exist.")
            else:
                done = res[res["result"] != "waiting"]
                m = st.columns(4)
                m[0].metric("Sector calls", len(res))
                m[1].metric("Old enough to check", len(done))
                for i, h in enumerate(predict.HORIZONS, start=2):
                    d = done[done["horizon"] == h]
                    m[i].metric(f"Hit rate, {h}", f"{100 * (d['result'] == 'hit').mean():.0f}%" if len(d) else "-",
                                help=f"{len(d)} checked")
                if len(done):
                    by = (done.groupby(["sector", "horizon"])["result"].agg(lambda s: (s == "hit").mean() * 100)
                          .unstack().round(0))
                    cnt = done.groupby("sector").size().rename("calls")
                    st.markdown("**Hit rate by sector (%)**")
                    st.dataframe(by.join(cnt), width="stretch")
                show = res.copy()
                for c in ("sector_return", "market_return", "relative"):
                    show[c] = show[c].map(lambda v: "" if pd.isna(v) else f"{100 * v:+.1f}%")
                show["published"] = show["published"].map(local)
                _cols = ["published", "title", "source", "score", "call", "sector", "etf", "horizon",
                         "sector_return", "market_return", "relative", "result"]
                _names = {"etf": "ETF", "sector_return": "Sector return", "market_return": "Market return",
                          "relative": "Relative to market"}
                st.dataframe(show[_cols].rename(columns=lambda c: _names.get(c, c.capitalize())),
                             hide_index=True, width="stretch")


if ADMIN:
    if _open("Admin"):
        with T["Admin"]:
            auth.require_admin()
            _pages = ["Sources"] + (["Access", "Activity"] if auth.enabled() else []) + ["Settings", "Source health"]
            def _keep_admin_page():
                # clicking the selected page again would clear it; keep showing that page instead
                if st.session_state.get("admin_page") is None:
                    st.session_state["admin_page"] = st.session_state.get("_admin_page_last", "Sources")
                st.session_state["_admin_page_last"] = st.session_state["admin_page"]
            if st.session_state.get("admin_page") not in _pages:
                st.session_state["admin_page"] = "Sources"
            try:
                _page = st.segmented_control("Admin page", _pages, key="admin_page", on_change=_keep_admin_page,
                                             label_visibility="collapsed") or "Sources"
            except AttributeError:
                _page = st.radio("Admin page", _pages, horizontal=True, key="admin_page", label_visibility="collapsed")
            if _page == "Sources":
                import sources_page
                sources_page.render()
            elif _page == "Access":
                import sources_page
                st.markdown(sources_page.SOURCES_CSS, unsafe_allow_html=True)
                admin_pages.render_access()
            elif _page == "Activity":
                admin_pages.render_activity()
            elif _page == "Settings":
                admin_pages.render_settings()
            else:
                fail_n, stale_d = S.get("source_health.failing_scans", 3), S.get("source_health.stale_days", 14)
                st.caption(f"Failing = the feed failed {fail_n}+ scans in a row. Stale = nothing new for {stale_d}+ days. "
                           "Fix a feed by finding its new address (`python manage.py find-feed https://site.com`) "
                           "or switch it off with `enabled: false` in sources.yaml.")
                if src_health.empty:
                    st.write("No feeds checked yet. Run a scan.")
                else:
                    names = {"failing": "Failing", "stale": "Stale", "warning": "Failed recently", "new": "Not checked yet", "ok": "OK"}
                    kinds = {"failing": "amber", "stale": "amber", "warning": "gray", "new": "blue", "ok": "gray"}
                    counts = src_health["status"].value_counts()
                    st.markdown('<div class="pill-row">' + "".join(
                        f'<span class="bdg {kinds[k]}">{names[k]}: {int(counts.get(k, 0))}</span>' for k in names if counts.get(k, 0)) + "</div>",
                        unsafe_allow_html=True)
                    view = pd.DataFrame({
                        "Status": src_health["status"].map(names), "Source": src_health["source"],
                        "Why": src_health["why"], "Newest item in feed": src_health["newest_item"].map(local),
                        "Last new item stored": src_health["last_new_item"].map(local),
                        "Failures in a row": src_health["failures_in_a_row"], "Items in feed": src_health["items_in_feed"],
                        "Feed address": src_health["feed_url"]})
                    st.dataframe(view, hide_index=True, width="stretch")

if ADMIN and len(timing):
    with st.expander(f"Scan history (average {fmt_duration(timing['duration_sec'].mean())} "
                     f"over the last {len(timing)} scans)"):
        hist = pd.DataFrame({
            "Ran at": timing["finished_at"].map(local),
            "Total": timing["duration_sec"].map(fmt_duration),
            "Fetching": timing["fetch_sec"].map(fmt_duration),
            "AI analysis": timing["ai_sec"].map(fmt_duration),
            "Feeds": timing["feeds_checked"],
            "Failed feeds": timing["feeds_failed"],
            "New items": timing["items_fetched"],
            "Analyzed": timing["items_analyzed"],
            "Skipped": timing.get("items_screened", pd.Series(dtype=float)).map(_num).astype("Int64"),
            "Repeats": timing.get("items_repeats", pd.Series(dtype=float)).map(_num).astype("Int64"),
            "AI calls": timing.get("ai_calls", pd.Series(dtype=float)).map(_num).astype("Int64"),
            "Mode": timing["demo"].map(lambda d: "demo" if d else "AI"),
        })
        st.dataframe(hist, hide_index=True, width="stretch")
        st.caption("Fetching = reading feeds and article pages; AI analysis = analysing items and checking "
                   "stories for changes (a rough split). Skipped = screened out before the AI; Repeats = same "
                   "story from another outlet (analysed once). The same lines are saved in logs/scan_history.log.")
