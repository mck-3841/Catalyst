"""Admin pages: Access (invites, sessions, two-step sign-in), Activity (sign-in log) and Settings
(AI spending cap, alerts, backups). Every change calls auth.require_admin() on the server first."""
import io
import os
import subprocess
import sys
from datetime import date, datetime, timedelta
from urllib.parse import urlparse

import pandas as pd
import streamlit as st

import alerts
import appstate
import auth
import auth_store as A
import budget
import ui
from config import APP_DIR


def app_url():
    u = (os.getenv("APP_URL") or "").strip().rstrip("/")
    if u:
        return u
    if os.getenv("FLY_APP_NAME"):
        return f"https://{os.getenv('FLY_APP_NAME')}.fly.dev"
    try:
        p = urlparse(st.context.url)
        return f"{p.scheme}://{p.netloc}"
    except Exception:
        return "https://YOUR-APP.fly.dev"


def _note(html, kind=""):
    st.markdown(f'<div class="notice {kind}">{html}</div>', unsafe_allow_html=True)


# ================================================================ Access
def _qr_png(uri):
    import qrcode
    img = qrcode.make(uri, box_size=6, border=2)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _twofa():
    st.markdown(ui.section("Two-step sign-in", "admin only"), unsafe_allow_html=True)
    if A.totp_enabled():
        _note(f"<b>On.</b> Signing in as admin needs the password and a 6-digit code from your authenticator app "
              f"(or one of your recovery codes; {A.recovery_left()} left).")
        c1, c2 = st.columns(2)
        with c1.form("new_rc", border=False):
            code = st.text_input("Current 6-digit code", key="rc_code", max_chars=6)
            if st.form_submit_button("Make 10 new recovery codes"):
                auth.require_admin()
                if A.verify_totp(code):
                    codes = A.new_recovery_codes()
                    A.replace_recovery_codes(codes)
                    st.session_state["_new_codes"] = codes
                    A.log_event("recovery codes replaced", True, "admin")
                    st.rerun()
                else:
                    st.error("That code didn't match. Try the newest code in the app.")
        with c2.form("off_2fa", border=False):
            code2 = st.text_input("Current 6-digit code ", key="off_code", max_chars=6)
            if st.form_submit_button("Turn two-step sign-in off",
                                     help=("On the server it is required, so you will be asked to set it up again "
                                           "right after you sign in." if auth.on_server() else None)):
                auth.require_admin()
                if A.verify_totp(code2):
                    A.reset_totp()
                    A.log_event("2FA turned off", True, "admin")
                    auth.logout()
                    st.rerun()
                else:
                    st.error("That code didn't match.")
        return
    if not auth.enabled():
        _note("Sign-in is off on this computer (no passwords set), so two-step sign-in isn't used here. "
              "Set it up on the Fly.io app.")
        return
    _note("Off. Add a 6-digit code to the admin sign-in with a free authenticator app such as "
          "<b>Proton Authenticator</b> (or Apple Passwords).", "amber")
    if "_totp_seed" not in st.session_state:
        if st.button("Set up two-step sign-in", type="primary", key="setup_2fa"):
            auth.require_admin()
            import pyotp
            st.session_state["_totp_seed"] = pyotp.random_base32()
            st.rerun()
        return
    import pyotp
    seed = st.session_state["_totp_seed"]
    uri = pyotp.TOTP(seed).provisioning_uri(name="admin", issuer_name="Catalyst")
    c1, c2 = st.columns([1, 2])
    c1.image(_qr_png(uri), width=200)
    c2.markdown("**1.** In Proton Authenticator tap **+**, then scan this QR code with the camera.  \n"
                "**2.** Or choose to enter the key by hand: account `Catalyst (admin)`, key below, time-based, 6 digits.")
    c2.code(" ".join(seed[i:i + 4] for i in range(0, len(seed), 4)), language=None)
    with c2.form("confirm_2fa", border=False):
        code = st.text_input("**3.** Type the 6-digit code the app shows", max_chars=6, key="confirm_code")
        go = st.form_submit_button("Confirm and turn on", type="primary")
    if go:
        auth.require_admin()
        if A.check_code_against_seed(seed, code):
            codes = A.new_recovery_codes()
            A.enable_totp(seed, codes)
            st.session_state.pop("_totp_seed", None)
            st.session_state["_new_codes"] = codes
            A.log_event("2FA turned on", True, "admin")
            # this session was made before 2FA existed: start a fresh admin session so it stays valid
            A.end_session(st.session_state.get("_sid"))
            auth._start("admin", via="2FA set up")
            st.rerun()
        else:
            st.error("That code didn't match. Wait for a new code and try again; check the phone's clock is automatic.")
    if st.button("Cancel set-up", key="cancel_2fa"):
        st.session_state.pop("_totp_seed", None)
        st.rerun()


def show_new_codes():
    """New recovery codes, shown once at the top of the page right after they are made."""
    codes = st.session_state.get("_new_codes")
    if not codes:
        return
    st.success("Two-step sign-in is ready. Save these 10 recovery codes now. Each works once, instead of a "
               "6-digit code, if you lose your phone. They won't be shown again.")
    st.code("\n".join(codes), language=None)
    st.download_button("Download recovery codes (.txt)", "Catalyst admin recovery codes\n\n" + "\n".join(codes) + "\n",
                       file_name="catalyst-recovery-codes.txt", key="dl_codes")
    if st.button("I've saved them", key="saved_codes"):
        st.session_state.pop("_new_codes", None)
        st.rerun()


def render_required_2fa():
    """The only screen an admin sees on the server until two-step sign-in is on."""
    auth.require_admin()
    st.markdown(ui.section("Set up two-step sign-in", "required before you can use the admin pages"),
                unsafe_allow_html=True)
    _note("<b>One more step.</b> This server is on the public internet, so the admin sign-in needs a 6-digit "
          "code as well as the password. Set it up once now (about a minute); after that you sign in with "
          "the password and the code from your authenticator app.", "amber")
    _twofa()
    if st.button("Sign out", key="logout_2fa_gate"):
        auth.logout()
        st.rerun()
    st.stop()


def invite_message(label, link, login_code, expires=None):
    """The text to send someone: their link, and their personal code for the sign-in page."""
    lines = ["You're invited to Catalyst, a market news dashboard.", ""]
    if link:
        lines += ["Open your personal link (it signs you in):", link, ""]
    lines += [f"Or go to {app_url()} on any device and type your personal sign-in code:", login_code, "",
              "Capitals and dashes don't matter. Please keep the link and the code to yourself."]
    if expires:
        lines.append(f"Access works until {expires}.")
    return "\n".join(lines)


def _show_new_invite_codes():
    made = st.session_state.get("_invite_made")
    if not made:
        return
    what = "Invite" if made.get("link") else "New sign-in code"
    st.success(f"{what} for **{made['label']}** is ready. Copy it now: the link and code are stored scrambled and "
               "can't be shown again. Anyone with either one can sign in as this guest until you revoke the invite.")
    c1, c2 = st.columns([3, 2])
    if made.get("link"):
        c1.caption("Personal link")
        c1.code(made["link"], language=None)
    c2.caption("Personal sign-in code (typed on the sign-in page)")
    c2.code(made["login_code"], language=None)
    st.caption("Message to send (copy button at the top right)")
    st.code(invite_message(made["label"], made.get("link"), made["login_code"], made.get("expires")), language=None)
    if st.button("Done", key="inv_done"):
        st.session_state.pop("_invite_made", None)
        st.rerun()


def _invites():
    st.markdown(ui.section("Guest invites", "a personal link and sign-in code for each person"),
                unsafe_allow_html=True)
    _show_new_invite_codes()
    with st.form("new_invite", border=True, clear_on_submit=True):
        c1, c2 = st.columns([2, 1])
        label = c1.text_input("Who is it for?", placeholder="Recruiter - Acme")
        exp_on = c2.checkbox("Expires", value=True)
        exp = c2.date_input("Expiry date", value=date.today() + timedelta(days=30), min_value=date.today(),
                            label_visibility="collapsed")
        note = st.text_input("Note (optional, only you see it)", placeholder="Sent with my resume on Dec 10")
        go = st.form_submit_button("Create invite link and code", type="primary")
    if go:
        auth.require_admin()
        if not label.strip():
            st.error("Give the invite a label, e.g. who it's for.")
        else:
            inv, code, login_code = A.create_invite(label, exp if exp_on else None, note)
            A.log_event("invite created", True, "admin", inv["label"])
            st.session_state["_invite_made"] = {"label": inv["label"], "link": f"{app_url()}/?invite={code}",
                                                "login_code": login_code, "expires": inv.get("expires")}
            st.rerun()
    invs = sorted(A.list_invites(), key=lambda i: i["created"], reverse=True)
    if not invs:
        st.markdown('<div class="quiet">No invites yet.</div>', unsafe_allow_html=True)
        return
    live = {k: v for k, v in A.sessions().items() if v.get("invite_id")}
    for inv in invs:
        state = A.invite_state(inv)
        kind = {"active": "blue", "expired": "gray", "revoked": "amber"}[state]
        n_live = sum(1 for v in live.values() if v["invite_id"] == inv["id"])
        c0, c2, c1 = st.columns([6, 1.3, 1.3], vertical_alignment="center")
        c0.markdown(
            f'<div class="src-row"><div class="src-name">{ui.esc(inv["label"])}</div>'
            f'<div class="src-url">{ui.esc(inv.get("note") or "")}</div><div class="src-meta">'
            f'<span class="bdg {kind}">{state}</span>'
            f'<span class="bdg gray">{inv.get("uses", 0)} sign-in{"s" if inv.get("uses", 0) != 1 else ""}</span>'
            f'<span class="bdg gray">last used: {ui.esc(A.et_text(inv["last_used"]) if inv.get("last_used") else "never")}</span>'
            f'<span class="bdg gray">expires: {ui.esc(inv.get("expires") or "never")}</span>'
            f'<span class="bdg gray">{n_live} signed in</span>'
            + ('' if inv.get("login_hash") else '<span class="bdg amber">no sign-in code yet</span>')
            + '</div></div>', unsafe_allow_html=True)
        if state == "active" and c2.button("New code" if inv.get("login_hash") else "Make code",
                                           key=f"nc_{inv['id']}", width="stretch",
                                           help="Make a new personal sign-in code for this person. The old code "
                                                "stops working; their link keeps working."):
            auth.require_admin()
            new = A.new_login_code(inv["id"])
            if new:
                A.log_event("sign-in code changed", True, "admin", inv["label"])
                st.session_state["_invite_made"] = {"label": inv["label"], "link": None, "login_code": new,
                                                    "expires": inv.get("expires")}
                st.rerun()
        if state == "active":
            if c1.button("Revoke", key=f"rv_{inv['id']}", width="stretch"):
                auth.require_admin()
                st.session_state["_confirm_revoke"] = inv["id"]
            if st.session_state.get("_confirm_revoke") == inv["id"]:
                st.warning(f"Revoke the invite for {inv['label']}? Their link stops working and they are signed out.")
                a, b = st.columns(2)
                if a.button("Yes, revoke", key=f"rvy_{inv['id']}", type="primary", width="stretch"):
                    auth.require_admin()
                    n = A.revoke_invite(inv["id"])
                    A.log_event("invite revoked", True, "admin", inv["label"], f"{n} session(s) ended")
                    st.session_state.pop("_confirm_revoke", None)
                    st.rerun()
                if b.button("Cancel", key=f"rvn_{inv['id']}", width="stretch"):
                    st.session_state.pop("_confirm_revoke", None)
                    st.rerun()
        elif c1.button("Delete", key=f"dl_{inv['id']}", width="stretch"):
            auth.require_admin()
            A.delete_invite(inv["id"])
            st.rerun()


def _sessions():
    st.markdown(ui.section("Who is signed in"), unsafe_allow_html=True)
    ss = A.sessions()
    gp = ("set (anyone with it can sign in as a guest)" if A.guest_password() else
          "IGNORED: shorter than 10 characters" if os.getenv("GUEST_PASSWORD", "").strip() else
          "not set (guests use invite links only)")
    _note(f"Shared guest password: <b>{gp}</b>. Change it with <code>fly secrets set GUEST_PASSWORD=...</code>; "
          "that signs out everyone who used it.")
    if ss:
        rows = [{"Who": ("admin" if v["role"] == "admin" else (v.get("label") or "guest")),
                 "Signed in": A.et_text(v["created"]), "Last active": A.et_text(v.get("last_seen")),
                 "Remember me": "yes" if v.get("remember") else "no",
                 "This browser": "yes" if k == st.session_state.get("_sid") else ""} for k, v in ss.items()]
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
    if st.button("Sign out everywhere", key="signout_all",
                 help="Ends every session, including remembered devices and this one."):
        auth.require_admin()
        auth.logout(everywhere=True)
        st.rerun()


def render_access():
    auth.require_admin()
    if not auth.enabled():
        _note("Sign-in is off on this computer (no ADMIN_PASSWORD or GUEST_PASSWORD), so invites and two-step "
              "sign-in aren't used here. They work on the Fly.io app.")
        return
    _invites()
    _twofa()
    _sessions()


# ================================================================ Activity
def render_activity():
    auth.require_admin()
    ev = A.read_events()
    st.markdown(ui.section("Sign-in activity", f"{len(ev)} events kept (Eastern time)"), unsafe_allow_html=True)
    if not ev:
        st.markdown('<div class="quiet">Nothing logged yet.</div>', unsafe_allow_html=True)
        return
    df = pd.DataFrame(ev)
    df["Time"] = df["ts"].map(A.et_text)
    df["Result"] = df["ok"].map(lambda x: "OK" if x else "Failed")
    c1, c2, c3 = st.columns([1.2, 1.2, 2])
    res = c1.selectbox("Result", ["All", "OK", "Failed"], key="act_res")
    who = c2.selectbox("Role", ["All", "admin", "guest"], key="act_role")
    q = c3.text_input("Search", placeholder="label, event, reason, network...", key="act_q")
    if res != "All":
        df = df[df["Result"] == res]
    if who != "All":
        df = df[df["role"] == who]
    if q:
        blob = (df["event"] + " " + df["label"] + " " + df["reason"] + " " + df["ip"] + " " + df["ua"]).str.lower()
        df = df[blob.str.contains(q.lower(), regex=False)]
    view = df.rename(columns={"event": "Event", "role": "Role", "label": "Invite / label", "reason": "Details",
                              "ip": "Network (coarse)", "ua": "Device"})
    st.dataframe(view[["Time", "Event", "Result", "Role", "Invite / label", "Details", "Network (coarse)", "Device"]],
                 hide_index=True, width="stretch", height=min(560, 40 + 35 * max(1, len(view))))
    st.caption("Networks are shortened (e.g. 203.0.113.0/24) so the log never stores a full address. The log keeps "
               "about 1 MB plus one older file; older lines are dropped automatically.")


# ================================================================ Settings
def _sync(src, dst):
    st.session_state[dst] = st.session_state[src]


def _cap_pair(label, key, value, help_):
    """A slider and a number box that always show the same value (edit either one)."""
    if f"{key}_num" not in st.session_state:
        st.session_state[f"{key}_num"] = float(value)
        st.session_state[f"{key}_sl"] = float(min(value, 50.0))
    top = max(50.0, float(st.session_state[f"{key}_num"]))
    if st.session_state[f"{key}_sl"] > top:
        st.session_state[f"{key}_sl"] = top
    c1, c2 = st.columns([4, 1.3], vertical_alignment="bottom")
    c1.slider(label, 0.0, top, step=0.5, key=f"{key}_sl", help=help_, format="$%.2f",
              on_change=_sync, args=(f"{key}_sl", f"{key}_num"))
    c2.number_input("Dollars", 0.0, 1000.0, step=0.5, key=f"{key}_num", format="%.2f",
                    on_change=_sync, args=(f"{key}_num", f"{key}_sl"))
    return float(st.session_state[f"{key}_num"])


def _budget():
    b = appstate.get("budget", {})
    s = budget.status()
    st.markdown(ui.section("AI spending cap", "estimated from each call's token count"), unsafe_allow_html=True)
    cap = s["monthly_cap"]
    pct = s["month_pct"]
    txt = (f"${s['month']:.2f} spent this month" + (f" of ${cap:.2f} ({pct * 100:.0f}%)" if cap else " (no cap)")
           + f" &middot; ${s['today']:.2f} today")
    st.markdown(f'<div class="scanmeta" style="padding:0 0 6px">{txt}</div>', unsafe_allow_html=True)
    st.progress(min(1.0, pct) if cap else 0.0)
    if s["over"]:
        _note("<b>Cap reached: AI analysis is paused.</b> Scans still save new articles; they'll be analysed once "
              "there's room. Raise the cap below or allow one scan over it.", "amber")
        if s["override_once"]:
            st.caption("One scan over the cap is allowed: the next scan will analyse.")
        elif st.button("Allow one scan over the cap", key="override_once"):
            auth.require_admin()
            appstate.update("budget.override_once", True)
            A.log_event("budget override once", True, "admin")
            st.rerun()
    monthly = _cap_pair("Monthly cap", "cap_m", float(b.get("monthly_cap", 5.0)),
                        "AI analysis pauses when this month's estimated spending reaches it. 0 = no cap.")
    use_daily = st.checkbox("Also limit spending per day", value=float(b.get("daily_cap") or 0) > 0, key="use_daily")
    daily = _cap_pair("Daily cap", "cap_d", float(b.get("daily_cap") or 0.5), "Resets at midnight Eastern.") \
        if use_daily else 0.0
    with st.expander(f"AI prices used for the estimate (checked {b.get('prices_checked', '?')})"):
        c1, c2, c3 = st.columns(3)
        p_in = c1.number_input("Input, $ per 1M tokens", budget.MIN_PRICE, 100.0, max(budget.MIN_PRICE, float(b.get("price_input", 0.30))), 0.01, format="%.3f")
        p_out = c2.number_input("Output, $ per 1M tokens", budget.MIN_PRICE, 100.0, max(budget.MIN_PRICE, float(b.get("price_output", 0.50))), 0.01, format="%.3f")
        p_ca = c3.number_input("Cached input, $ per 1M", budget.MIN_PRICE, 100.0, max(budget.MIN_PRICE, float(b.get("price_cached", 0.075))), 0.005, format="%.3f")
        checked = st.text_input("Prices checked on", b.get("prices_checked", ""))
        st.caption("Defaults are grok-3-mini's list prices ($0.30 in, $0.50 out, $0.075 cached input per 1 million "
                   "tokens), checked Dec 10, 2026. grok-3-mini's thinking (reasoning) tokens are billed as output. "
                   "If you switch MODEL, update these from xAI's pricing page. This cap is an estimate made by "
                   "Catalyst; for a hard stop, also use prepaid credits with auto top-up off in the xAI console.")
    if st.button("Save spending settings", type="primary", key="save_budget"):
        auth.require_admin()
        for k, v in (("monthly_cap", monthly), ("daily_cap", daily), ("price_input", p_in), ("price_output", p_out),
                     ("price_cached", p_ca), ("prices_checked", checked.strip())):
            appstate.update(f"budget.{k}", v)
        A.log_event("spending settings saved", True, "admin", reason=f"monthly ${monthly:.2f}, daily ${daily:.2f}")
        st.success("Saved.")
        st.rerun()
    hist = budget.history()
    if hist:
        h = pd.DataFrame(hist, columns=["Day", "Cost ($)", "AI calls", "Input tokens", "Output tokens"])
        h["Cost ($)"] = h["Cost ($)"].round(4)
        with st.expander("Spending by day (last 31 days)"):
            st.dataframe(h.iloc[::-1], hide_index=True, width="stretch")


def _alerts():
    st.markdown(ui.section("Email alerts"), unsafe_allow_html=True)
    _note(f"<b>{ui.esc(alerts.describe())}.</b> Alerts: scan failed, archive push failed, nightly backup failed, many "
          "failed sign-ins or a sign-in pause, spending at 80% and 100% of the cap, GitHub token expiring or "
          "failing, and (optional) an admin sign-in from a new device. Each kind is sent at most once an hour.")
    nd = st.checkbox("Email me when someone signs in as admin from a new device",
                     value=bool(appstate.get("alerts.new_admin_device", True)), key="nd_alert")
    if nd != bool(appstate.get("alerts.new_admin_device", True)):
        auth.require_admin()
        appstate.update("alerts.new_admin_device", nd)
    if st.button("Send test alert", key="test_alert"):
        auth.require_admin()
        ok, msg = alerts.send("test", "This is a test alert from Catalyst's Settings page. If you're reading it, "
                                      "alerts work.", force=True)
        (st.success if ok else st.error)(msg)
    rec = alerts.recent(8)
    if rec:
        with st.expander("Recent alerts"):
            st.code("\n".join(rec), language=None)


def _backup():
    st.markdown(ui.section("Backups"), unsafe_allow_html=True)
    last = appstate.get("backup.last")
    repo = (os.getenv("BACKUP_REPO") or "").strip()
    where = f"the private GitHub repo <b>{ui.esc(repo)}</b>" if repo else "this computer's data folder only (BACKUP_REPO not set)"
    if last:
        when = datetime.fromisoformat(last["time"]).strftime("%a %b %-d, %Y %-I:%M %p ET")
        _note(f"Last backup {when}: <b>{'OK' if last['ok'] else 'FAILED'}</b>. {ui.esc(last['message'])}",
              "" if last["ok"] else "amber")
    else:
        _note("No backup yet.")
    st.caption(f"Backups go to {where.replace('<b>', '').replace('</b>', '')}, nightly at about 2:00 Eastern on the "
               "server: 7 daily and 4 weekly copies. The two-step sign-in seed and all secrets are never included.")
    if st.button("Back up now", key="backup_now"):
        auth.require_admin()
        with st.spinner("Backing up"):
            p = subprocess.run([sys.executable, str(APP_DIR / "manage.py"), "backup"], cwd=APP_DIR, capture_output=True,
                               text=True, timeout=900)
        (st.success if p.returncode == 0 else st.error)(ui.clean((p.stdout + p.stderr).strip()[-800:]) or "Done.")


def _disk():
    import health
    st.markdown(ui.section("Data disk"), unsafe_allow_html=True)
    d = health.disk()
    _note(ui.esc(health.disk_text(d)) + (". <b>Nearly full:</b> make it bigger with "
          "<code>fly volumes extend VOLUME_ID -s 3</code> (<code>fly volumes list</code> shows the id)."
          if d and d["low"] else "."), "amber" if d and d["low"] else "")


def render_settings():
    auth.require_admin()
    _budget()
    _alerts()
    _backup()
    _disk()
