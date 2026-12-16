"""The admin-only "Sources" tab: add, switch on/off and remove feeds in the browser.

Every change writes sources.yaml (config.SOURCES_FILE: /data/sources.yaml on Fly.io, the app folder on
a local run) through sources_file.py, and takes effect on the next scan. Every write calls
auth.require_admin() first, so a guest can never change the list even if a request is forged.
"""
import html

import streamlit as st

import auth
import find_feed
import sources_file as SF

NEW_CATEGORY = "New category..."
HEALTH_NAMES = {"failing": "Failing", "stale": "Stale", "warning": "Failed recently", "new": "Not checked yet",
                "ok": "OK"}
HEALTH_KINDS = {"failing": "amber", "stale": "amber", "warning": "gray", "new": "blue", "ok": "gray"}

SOURCES_CSS = """<style>
.src-row{border-top:1px solid var(--line);padding:10px 0 2px;}
.src-name{font-size:15px;font-weight:700;color:var(--ink);line-height:1.3;}
.src-name.off{color:var(--gray);}
.src-url{font-size:12.5px;color:var(--gray);word-break:break-all;margin-top:2px;}
.src-url a{color:var(--gray);text-decoration:none;}
.src-url a:hover{color:var(--blue);text-decoration:underline;}
.src-meta{display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin-top:6px;}
.src-health{font-size:12.5px;color:var(--gray);}
.src-head{display:grid;grid-template-columns:1fr 110px 110px;gap:8px;color:var(--gray);font-size:12px;
 font-weight:700;letter-spacing:.05em;text-transform:uppercase;border-bottom:1px solid var(--line);padding:6px 0;}
.found{border:1px solid var(--line);border-radius:12px;padding:12px 14px;margin:6px 0 10px;background:#fff;}
.found .ft{font-size:15px;font-weight:700;color:var(--ink);}
.found ul{margin:6px 0 0 18px;padding:0;font-size:13px;color:#434651;}
.found li{margin:2px 0;}
@media (max-width:680px){.src-head{display:none;}}
</style>"""


def _esc(s):
    return html.escape(str(s if s is not None else ""))


def _flash(kind, text):
    st.session_state["_src_flash"] = (kind, text)


def _show_flash():
    f = st.session_state.pop("_src_flash", None)
    if not f:
        return
    kind, text = f
    (st.success if kind == "ok" else st.error)(text)


def _health_map():
    """{source name: (status, why)} from the last scans (feed_health table)."""
    out = {}
    try:
        from db import connect
        import health
        con = connect()
        for r in health.report(con):
            out[r["source"]] = (r["status"], r["why"])
        # disabled sources are not in health.report; read their last known state directly
        for r in con.execute("SELECT source, consecutive_failures, last_error, last_checked FROM feed_health"):
            if r[0] not in out:
                if not r[3]:
                    continue
                if (r[1] or 0) > 0:
                    out[r[0]] = ("warning", f"failed the last {r[1]} scan(s): {r[2] or ''}")
                else:
                    out[r[0]] = ("ok", "")
        con.close()
    except Exception:
        pass
    return out


# ---------------------------------------------------------------- add a source
def _discover(url):
    url = find_feed.normalize_url(url)
    if not url:
        return None, "Enter a web address that starts with http:// or https://."
    if not find_feed.is_public_http_url(url):
        return None, "That address can't be reached from here (it isn't a public website). Check the spelling."
    try:
        feeds = find_feed.find_feeds(url, include_self=True)
    except Exception as e:
        return None, f"Could not check that address ({e.__class__.__name__})."
    if not feeds:
        return [], (f"No working feed was found at {url}. The site may not offer an RSS feed, or it may block "
                    "automated readers. If you know the feed address, paste that instead.")
    return feeds, ""


def _add_section():
    st.markdown(SOURCES_CSS, unsafe_allow_html=True)
    st.markdown(__import__("ui").section("Add a source", "Paste a website or feed address"), unsafe_allow_html=True)
    with st.form("src_find", border=False, clear_on_submit=False):
        c1, c2 = st.columns([5, 1.2], vertical_alignment="bottom")
        url = c1.text_input("Website or feed address", placeholder="https://www.example.org",
                            key="src_find_url")
        go = c2.form_submit_button("Find feed", type="primary", width="stretch")
    if go:
        with st.spinner("Looking for feeds..."):
            feeds, msg = _discover(url)
        st.session_state["_src_found"] = [] if feeds is None else feeds
        st.session_state["_src_found_msg"] = msg
        st.session_state["_src_found_for"] = url

    feeds = st.session_state.get("_src_found")
    msg = st.session_state.get("_src_found_msg", "")
    if feeds is None:
        return
    if not feeds:
        st.error(msg)
        return

    labels = [f"{f['title'] or f['url']}  ({f['items']} items, newest {f['newest']})" for f in feeds]
    if len(feeds) > 1:
        pick = st.radio(f"{len(feeds)} working feeds found. Choose one:", range(len(feeds)),
                        format_func=lambda i: labels[i], key="src_pick")
    else:
        pick = 0
        st.markdown('<div class="notice">1 working feed found.</div>', unsafe_allow_html=True)
    f = feeds[pick]
    recent = "".join(
        f"<li>{_esc(r['date'] or 'no date')} &nbsp; {_esc(r['title'])}</li>" for r in f.get("recent") or [])
    st.markdown(
        f'<div class="found"><div class="ft">{_esc(f["title"] or "(no title)")}</div>'
        f'<div class="src-url">{_esc(f["url"])}</div>'
        f'<div class="src-meta"><span class="bdg blue">{f["items"]} items</span>'
        f'<span class="bdg gray">Newest: {_esc(f["newest"])}</span></div>'
        + (f"<ul>{recent}</ul>" if recent else "") + "</div>", unsafe_allow_html=True)

    dup = SF.find_duplicate("", f["url"])
    if dup:
        s = dup[1]
        state = "" if s["enabled"] else " It is switched off; you can switch it on in the list below."
        st.warning(f'That feed is already in the list as "{s["name"]}".{state}')

    cats = SF.categories()
    with st.form("src_add", border=False):
        c1, c2 = st.columns(2)
        name = c1.text_input("Name", value=f["title"] or "", key=f"src_name_{pick}_{f['url']}")
        cat_choice = c2.selectbox("Category", cats + [NEW_CATEGORY], index=None, placeholder="Choose a category",
                                  key="src_cat")
        new_cat = ""
        if cat_choice == NEW_CATEGORY:
            new_cat = st.text_input("New category name", key="src_new_cat")
        c3, c4 = st.columns(2)
        typ = c3.radio("Type", ["news", "research"], horizontal=True, key="src_type",
                       help="research = reports, working papers and briefs (Research tab). news = everything else.")
        paywalled = c4.checkbox("Paywalled (headlines and summaries only)", key="src_pay")
        add = st.form_submit_button("Add source", type="primary")
    if add:
        auth.require_admin()
        category = new_cat.strip() if cat_choice == NEW_CATEGORY else cat_choice
        if not category:
            st.error("Choose a category, or choose \"New category...\" and type a name for it.")
            return
        nd = SF.find_duplicate(name, f["url"])
        if nd:
            s = nd[1]
            state = "" if s["enabled"] else " (it is switched off; switch it on in the list below)"
            if nd[0] == "feed":
                st.error(f'That feed is already in the list as "{s["name"]}"{state}. Nothing was added.')
            else:
                st.error(f'A source named "{s["name"]}" is already in the list{state}. Pick a different name. '
                         "Nothing was added.")
            return
        # test the feed again right before saving, so a feed that stopped working isn't added
        with st.spinner("Testing the feed..."):
            ok = find_feed.test_feed(f["url"])
        if not ok:
            st.error("The feed did not pass the test just now (no items could be read), so it was not added. "
                     "Try Find feed again.")
            return
        try:
            SF.add_source(name, category, typ, f["url"], enabled=True, paywalled=paywalled)
        except SF.SourceError as e:
            st.error(str(e))
            return
        for k in ("_src_found", "_src_found_msg", "_src_found_for"):
            st.session_state.pop(k, None)
        _flash("ok", f'Added "{name.strip()}" to {category}. It will be scanned from the next scan.')
        st.rerun()


# ---------------------------------------------------------------- list
def _toggle_changed(index, name, key):
    auth.require_admin()
    want = bool(st.session_state.get(key))
    # a switch is tied to a position in the file; if the list changed since the page was drawn, don't touch
    # whatever source is at that position now
    current = SF.list_sources()
    if index >= len(current) or current[index]["name"] != name:
        st.session_state.pop(key, None)
        _flash("err", "The source list changed since this page was loaded. Please try again.")
        return
    try:
        SF.set_enabled(index, want, expect_name=name)
        _flash("ok", f'"{name}" is switched {"on" if want else "off"}. '
                     f'The next scan will {"include" if want else "skip"} it.')
    except SF.SourceError as e:
        _flash("err", str(e))


@st.dialog("Remove source")
def _confirm_remove(index, name):
    st.write(f'Remove **{name}** from the source list?')
    st.caption("Its block is deleted from sources.yaml. Articles already saved from it stay in the dashboard. "
               "A backup of the file is kept, and you can also just switch a source off instead.")
    c1, c2 = st.columns(2)
    if c1.button("Remove", type="primary", width="stretch", key="src_rm_yes"):
        auth.require_admin()
        try:
            SF.remove_source(index, expect_name=name)
            _flash("ok", f'Removed "{name}" from the source list.')
        except SF.SourceError as e:
            _flash("err", str(e))
        st.rerun()
    if c2.button("Cancel", width="stretch", key="src_rm_no"):
        st.rerun()


def _list_section():
    try:
        srcs = SF.list_sources()
    except Exception as e:
        st.error(f"Could not read the source list ({e}).")
        return
    on = sum(1 for s in srcs if s["enabled"] and s["feed_url"])
    st.markdown(__import__("ui").section("Your sources", f"{len(srcs)} in the list, {on} switched on with a feed"),
                unsafe_allow_html=True)
    c1, c2, c3 = st.columns([3, 2, 1.6])
    q = c1.text_input("Search sources", placeholder="Search by name or address", key="src_q",
                      label_visibility="collapsed")
    cat = c2.selectbox("Category", ["All categories"] + SF.categories(), key="src_filter_cat",
                       label_visibility="collapsed")
    show = c3.selectbox("Show", ["All", "Switched on", "Switched off"], key="src_filter_on",
                        label_visibility="collapsed")
    health = _health_map()

    shown = []
    for s in srcs:
        if q and q.lower() not in (s["name"] + " " + s["feed_url"]).lower():
            continue
        if cat != "All categories" and s["category"] != cat:
            continue
        if show == "Switched on" and not s["enabled"]:
            continue
        if show == "Switched off" and s["enabled"]:
            continue
        shown.append(s)
    if not shown:
        st.markdown('<div class="quiet">No sources match.</div>', unsafe_allow_html=True)
        return

    widths = [6, 1.3, 1.2]
    h = st.columns(widths)
    h[0].markdown('<div class="src-head" style="grid-template-columns:1fr"><span>Source</span></div>',
                  unsafe_allow_html=True)
    h[1].markdown('<div class="src-head" style="grid-template-columns:1fr"><span>On / off</span></div>',
                  unsafe_allow_html=True)
    h[2].markdown('<div class="src-head" style="grid-template-columns:1fr"><span></span></div>',
                  unsafe_allow_html=True)
    for s in shown:
        c0, c1, c2 = st.columns(widths, vertical_alignment="center")
        url = s["feed_url"]
        url_html = (f'<a href="{__import__("ui").href(url)}" target="_blank" rel="noopener">{_esc(url)}</a>' if url
                    else "No feed address")
        badges = [f'<span class="bdg gray">{_esc(s["category"])}</span>']
        if s["type"] == "research":
            badges.append('<span class="bdg gray">research</span>')
        if s.get("kind"):
            badges.append('<span class="bdg blue">data feed</span>')
        if s["paywalled"]:
            badges.append('<span class="bdg gray">paywalled</span>')
        if not s["enabled"]:
            badges.append('<span class="bdg amber">off</span>')
        hs = health.get(s["name"])
        health_html = ""
        if hs and url:
            st_, why = hs
            health_html = (f'<span class="bdg {HEALTH_KINDS.get(st_, "gray")}">{HEALTH_NAMES.get(st_, st_)}</span>'
                           + (f'<span class="src-health">{_esc(why)}</span>' if why and st_ != "ok" else ""))
        elif url and s["enabled"]:
            health_html = '<span class="bdg blue">Not checked yet</span>'
        c0.markdown(
            f'<div class="src-row"><div class="src-name{"" if s["enabled"] else " off"}">{_esc(s["name"])}</div>'
            f'<div class="src-url">{url_html}</div>'
            f'<div class="src-meta">{"".join(badges)}{health_html}</div></div>', unsafe_allow_html=True)
        key = f"src_on_{s['index']}"
        c1.toggle("On", value=s["enabled"], key=key, label_visibility="collapsed",
                  disabled=not url, help=None if url else "This source has no feed address.",
                  on_change=_toggle_changed, args=(s["index"], s["name"], key))
        if c2.button("Remove", key=f"src_rm_{s['index']}", width="stretch"):
            auth.require_admin()
            _confirm_remove(s["index"], s["name"])


def render():
    auth.require_admin()
    import config
    where = f"the server's copy ({SF.sources_path()})" if config.DATA_DIR != config.APP_DIR / "data" \
        else "sources.yaml in the app folder"
    st.markdown(f'<div class="notice">Changes here are saved to {where} and are used from the <b>next scan</b>. '
                "No redeploy is needed. A backup copy is saved before every change (the last 5 are kept).</div>",
                unsafe_allow_html=True)
    _show_flash()
    _add_section()
    st.markdown("<div style='height:18px'></div>", unsafe_allow_html=True)
    _list_section()
