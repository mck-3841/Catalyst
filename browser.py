"""Small helpers that talk to the visitor's browser: read and write cookies.

Streamlit can READ cookies (st.context.cookies, available when the page is opened). To WRITE one we run
a few lines of JavaScript in an invisible frame; the cookie then arrives with the next page load.
Used for guests' "Remember me" (a signed session cookie; admins are never remembered) and saved filters.
"""
import json
from urllib.parse import quote, unquote

import streamlit as st

HIDE_CSS = ('<style>.stElementContainer:has(iframe[height="0"]),div[data-testid="stElementContainer"]:has(iframe'
            '[title="st.iframe"][height="0"]){display:none!important;}</style>')


def get_cookie(name):
    try:
        v = st.context.cookies.get(name)
    except Exception:
        return None
    return unquote(v) if v else None


def queue_cookie(name, value, days=30):
    """Set (value) or delete (value=None) a cookie on the next draw of the page."""
    st.session_state.setdefault("_cookie_ops", []).append((name, value, days))


def emit(slot=None):
    """Write any queued cookie changes. Pass a slot made with st.empty() at a fixed place near the top of
    every page draw, so adding or removing this hidden helper never shifts the elements after it (a shift
    makes Streamlit redraw the tabs and jump back to the first one)."""
    ops = st.session_state.pop("_cookie_ops", None)
    if not ops:
        return
    js = []
    for name, value, days in ops:
        if value is None:
            js.append(f'd.cookie = "{name}=; Max-Age=0; Path=/; SameSite=Lax" + sec;')
        else:
            js.append(f'd.cookie = "{name}=" + {json.dumps(quote(value, safe=""))} + '
                      f'"; Max-Age={int(days * 86400)}; Path=/; SameSite=Lax" + sec;')
    script = ("<script>(function(){var w=window.parent||window;var d=w.document;"
              "var sec=(w.location.protocol==='https:')?'; Secure':'';" + "".join(js) + "})();</script>")
    import streamlit.components.v1 as components
    with (slot.container() if slot is not None else st.container()):
        st.markdown(HIDE_CSS, unsafe_allow_html=True)
        components.html(script, height=0)


def client_info():
    """(coarse ip, user agent). The IP is shortened (IPv4 /24, IPv6 /48) so the log never holds a full address."""
    ip, ua = "", ""
    try:
        h = st.context.headers
        ua = h.get("User-Agent", "") or ""
        ip = (h.get("Fly-Client-IP") or (h.get("X-Forwarded-For") or "").split(",")[0]).strip()
    except Exception:
        pass
    if not ip:
        try:
            ip = st.context.ip_address or ""
        except Exception:
            ip = ""
    return coarse_ip(ip), ua


def coarse_ip(ip):
    ip = (ip or "").strip()
    if not ip:
        return ""
    if ":" in ip:
        parts = ip.split(":")
        return ":".join(parts[:3]) + "::/48"
    parts = ip.split(".")
    return ".".join(parts[:3]) + ".0/24" if len(parts) == 4 else ip


def short_ua(ua):
    ua = ua or ""
    dev = "iPhone" if "iPhone" in ua else "iPad" if "iPad" in ua else "Android" if "Android" in ua else \
        "Mac" if "Macintosh" in ua else "Windows" if "Windows" in ua else "Linux" if "Linux" in ua else "other"
    br = "Edge" if "Edg/" in ua else "Chrome" if "Chrome/" in ua or "CriOS" in ua else \
        "Firefox" if "Firefox" in ua or "FxiOS" in ua else "Safari" if "Safari" in ua else "browser"
    return f"{br} on {dev}" if ua else ""
