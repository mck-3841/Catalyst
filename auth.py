"""Sign-in for Catalyst (used when it runs on a server such as Fly.io).

Sign-in is ALWAYS on when the app runs on a server (Fly.io sets FLY_APP_NAME; CATALYST_REQUIRE_LOGIN=1 forces it
anywhere else). If the password secrets are missing there, nobody can sign in: the app fails closed, never open.
start.sh also refuses to start on Fly without a long ADMIN_PASSWORD.
Run locally (no FLY_APP_NAME, no passwords), the dashboard opens straight away as admin.

Ways in
  * ADMIN_PASSWORD + a 6-digit code. On a server two-step sign-in is REQUIRED: after the first password sign-in
    the admin sees only the set-up screen until it is turned on. Admin sign-ins are never remembered: they last
    until the browser tab is closed or refreshed (at most 12 hours).
  * a personal invite link  https://YOUR-APP.fly.dev/?invite=CODE
  * the invite's personal sign-in code (e.g. SAM-K7PQ-3XWM), typed in the sign-in box on any device
  * GUEST_PASSWORD, an optional shared guest password (fallback; ignored on a server if under 10 characters)
Guests are read-only: they can never run a scan, write a briefing, or cause any AI call.

Security notes
  * Passwords and codes are compared in constant time; invite codes and recovery codes are stored hashed.
  * Lockouts: 10 wrong tries from the same network (IPv4 /24, IPv6 /48) -> 15 minutes. 200 from anywhere
    within 15 minutes -> password sign-ins pause for 15 minutes (and an alert is sent). Invite links are not
    paused by that (their codes are long and random), so a flood of bad guesses can't lock real guests out,
    and neither is a browser + network that has signed in as admin before, so it can't lock you out either.
  * 6-digit codes: after a correct admin password, 20 wrong codes in 24 hours lock code entry (alerts at 3 and
    20). Unlock: python manage.py clear-lockouts.
    (A 5-try limit per browser session also exists, but reloading the page starts a new session, so the
    network limit is the one that matters.)
  * "Remember me" (guests only) keeps a guest signed in for 30 days with a signed cookie. It stops working when
    the guest password changes or the invite is revoked, or you click "Sign out everywhere".
"""
import hmac
import fcntl
import json
import os
import time

import streamlit as st

import auth_store as A
import browser
import config

MAX_TRIES = 5                 # wrong tries per browser session...
LOCK_SECONDS = 15 * 60        # ...then that session waits this long
IP_MAX = 10                   # wrong tries from one network (coarse IP) within GLOBAL_WINDOW
GLOBAL_MAX = 200              # wrong tries from anywhere within GLOBAL_WINDOW...
GLOBAL_WINDOW = 15 * 60       # ...pause every sign-in until the window passes
BURST = 10                    # this many failures in the window sends a "many failed sign-ins" alert
CODE_WINDOW = 5 * 60          # time allowed to type the 6-digit code after the password
THROTTLE_FILE = config.DATA_DIR / "login_throttle.json"
MIN_ADMIN_LEN = 16            # on a server, a shorter ADMIN_PASSWORD is not accepted at all


def _pw(name):
    return os.getenv(name, "").strip()


def on_server():
    """True on Fly.io (FLY_APP_NAME is set there automatically) or when CATALYST_REQUIRE_LOGIN=1."""
    return bool(os.getenv("FLY_APP_NAME")) or os.getenv("CATALYST_REQUIRE_LOGIN", "").strip().lower() in ("1", "true", "yes")


def enabled():
    """Sign-in on? Always on a server (fails closed if the secrets are missing); locally only if a password is set."""
    return on_server() or bool(_pw("ADMIN_PASSWORD") or A.guest_password())


def _admin_pw():
    """The admin password, or '' when it may not be used (missing, or too short on a server)."""
    pw = _pw("ADMIN_PASSWORD")
    if on_server() and len(pw) < MIN_ADMIN_LEN:
        return ""
    return pw


def needs_2fa_setup():
    """True when the admin must set up two-step sign-in before doing anything else (servers only).
    REQUIRE_2FA=false turns this off (not recommended)."""
    if not enabled() or not on_server():
        return False
    if os.getenv("REQUIRE_2FA", "true").strip().lower() in ("0", "false", "no", "off"):
        return False
    return not A.totp_enabled()


def role():
    """'admin' or 'guest' when sign-in is on; 'admin' when it is off (local run)."""
    if not enabled():
        return "admin"
    return st.session_state.get("_role")


def is_admin():
    return role() == "admin"


def guest_label():
    return st.session_state.get("_label", "")


def require_admin():
    """Guard for anything that changes data or calls the AI. Re-checks the server-side session, so a
    revoked or signed-out session can't keep acting. Stops the script for anyone else."""
    if not enabled():
        return
    ok = st.session_state.get("_role") == "admin"
    if ok:
        rec, _ = A.check_session(st.session_state.get("_sid"))
        ok = bool(rec) and rec.get("role") == "admin"
    if not ok:
        st.error("This needs the admin sign-in.")
        st.stop()


# ---------- throttle (a small JSON file next to the database) ----------
def _throttle(add_ip=None):
    """Return (all recent failure times, {ip: times}); optionally record a failure. File-locked."""
    now = time.time()
    try:
        THROTTLE_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(THROTTLE_FILE, "a+", encoding="utf-8") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            f.seek(0)
            try:
                data = json.loads(f.read() or "{}")
            except ValueError:
                data = {}
            if isinstance(data, list):               # older format: just a list of times
                data = {"all": data, "ip": {}}
            times = [t for t in data.get("all", []) if now - t < GLOBAL_WINDOW]
            ips = {k: [t for t in v if now - t < GLOBAL_WINDOW] for k, v in (data.get("ip") or {}).items()}
            ips = {k: v for k, v in ips.items() if v}
            if add_ip is not None:
                times.append(now)
                ips.setdefault(add_ip or "?", []).append(now)
                f.seek(0)
                f.truncate()
                f.write(json.dumps({"all": times, "ip": ips}))
            fcntl.flock(f, fcntl.LOCK_UN)
            return times, ips
    except OSError:
        return [], {}


def global_wait():
    """Seconds until password sign-ins may be tried again after a flood of failures (0 = not paused)."""
    times, _ = _throttle()
    if len(times) >= GLOBAL_MAX:
        return int(GLOBAL_WINDOW - (time.time() - sorted(times)[-GLOBAL_MAX])) + 1
    return 0


def ip_wait(ip):
    _, ips = _throttle()
    t = ips.get(ip or "?", [])
    if len(t) >= IP_MAX:
        return int(GLOBAL_WINDOW - (time.time() - sorted(t)[-IP_MAX])) + 1
    return 0


def session_wait():
    until = st.session_state.get("_locked_until", 0)
    return max(0, int(until - time.time()))


def locked_message(seconds):
    mins = max(1, (seconds + 59) // 60)
    return f"Too many attempts. Sign-in is locked; try again in {mins} minute{'s' if mins != 1 else ''}."


def _wait_now(invite=False):
    """Lockout seconds left for this visitor. Invite links, and devices that have signed in as admin before
    (same browser and network), skip the global pause, so a flood of bad guesses can't lock you out."""
    ip, ua = browser.client_info()
    wait = session_wait() or ip_wait(ip)
    if wait or invite:
        return wait
    g = global_wait()
    if g and A.known_admin_device(A.device_id(ua, ip)):
        return 0
    return g


def _fail(event, reason, role_="", label=""):
    """Record a failed attempt everywhere. Returns the message to show."""
    ip, ua = browser.client_info()
    A.log_event(event, False, role_, label, reason, ip, browser.short_ua(ua))
    before, _ = _throttle()
    times, ips = _throttle(add_ip=ip)
    try:
        import alerts
        if len(times) == BURST:
            alerts.send("login_burst", f"{BURST} wrong sign-in attempts in the last 15 minutes. Latest: {reason}, "
                                       f"network {ip or 'unknown'}, {browser.short_ua(ua)}.")
        if len(before) < GLOBAL_MAX <= len(times):
            A.log_event("global pause", False, reason=f"{GLOBAL_MAX} failures in 15 minutes; all sign-ins paused")
            alerts.send("login_pause", f"{GLOBAL_MAX} wrong attempts in 15 minutes, so password sign-ins are paused "
                                       "for 15 minutes (invite links still work; signed-in people stay signed in). "
                                       "If this keeps happening, someone is guessing: consider changing the passwords.")
        if len(ips.get(ip or "?", [])) == IP_MAX:
            A.log_event("network lockout", False, reason=f"{IP_MAX} failures from this network", ip=ip)
    except Exception as e:
        print(f"(sign-in alert failed: {e})")
    fails = st.session_state.get("_fails", 0) + 1
    st.session_state["_fails"] = fails
    time.sleep(1.0)                      # slows down guessing a little
    if fails >= MAX_TRIES:
        st.session_state["_locked_until"] = time.time() + LOCK_SECONDS
        st.session_state["_fails"] = 0
        A.log_event("lockout", False, reason=f"{MAX_TRIES} wrong tries in one browser session", ip=ip,
                    ua=browser.short_ua(ua))
        return "Too many wrong tries. Sign-in is locked for 15 minutes."
    left = MAX_TRIES - fails
    return f"That didn't work. {left} attempt{'s' if left != 1 else ''} left."


def _start(role_, invite=None, remember=False, via=""):
    if role_ == "admin":
        remember = False                 # admin sign-ins are never remembered (no admin cookie exists)
    ip, ua = browser.client_info()
    dev = A.device_id(ua, ip)
    label = invite["label"] if invite else ("admin" if role_ == "admin" else "shared guest password")
    sid = A.create_session(role_, invite["id"] if invite else None, remember, label, dev)
    st.session_state.update({"_role": role_, "_sid": sid, "_label": label if role_ == "guest" else "",
                             "_fails": 0, "_cookie_checked": True})
    st.session_state.pop("_login_msg", None)
    st.session_state.pop("_pending_admin", None)
    if remember:
        browser.queue_cookie(A.COOKIE, A.cookie_value(sid), A.REMEMBER_DAYS)
    if invite:
        A.record_invite_use(invite["id"])
    A.log_event("sign-in", True, role_, label if role_ == "guest" else "", via + (" + remember me" if remember else ""),
                ip, browser.short_ua(ua))
    if role_ == "admin":
        try:
            import appstate
            if A.note_admin_device(dev) and appstate.get("alerts.new_admin_device", True):
                import alerts
                alerts.send("new_admin_device", f"Someone signed in as admin from a device not seen before: "
                                                f"{browser.short_ua(ua) or 'unknown browser'}, network {ip or 'unknown'}. "
                                                "If this wasn't you, change ADMIN_PASSWORD and use Sign out everywhere.")
        except Exception as e:
            print(f"(new-device check failed: {e})")


def check_password(given):
    """'admin', 'guest' or None. Both comparisons always run (constant time, no early exit)."""
    given_b = (given or "").encode("utf-8")
    admin, guest = _admin_pw().encode("utf-8"), A.guest_password().encode("utf-8")
    is_a = bool(admin) and hmac.compare_digest(given_b, admin)
    is_g = bool(guest) and hmac.compare_digest(given_b, guest)
    return "admin" if is_a else ("guest" if is_g else None)


def attempt(given, remember=False):
    """Try a password or invite code. Returns (result, message): result is 'admin', 'guest',
    'code' (the admin password was right; now ask for the 6-digit code) or None."""
    wait = _wait_now()
    if wait:
        return None, locked_message(wait)
    who = check_password(given)
    if who == "admin":
        if A.totp_enabled():
            st.session_state["_pending_admin"] = {"t": time.time()}
            return "code", ""
        _start("admin", via="password" + (" (two-step sign-in not set up yet)" if needs_2fa_setup() else ""))
        return "admin", ""
    if who == "guest":
        _start("guest", remember=remember, via="shared guest password")
        return "guest", ""
    inv, why = A.find_invite(given) if (given or "").strip() else (None, "empty")
    if inv:
        norm = A.normalise_login_code(given)
        typed_code = bool(norm) and hmac.compare_digest(A._login_hash(norm), inv.get("login_hash") or "x")
        _start("guest", invite=inv, remember=remember, via="personal sign-in code" if typed_code else "invite code")
        return "guest", ""
    reason = "wrong password" if why == "unknown invite code" else why
    return None, _fail("sign-in", reason)


def attempt_code(code):
    """Second step for the admin. Accepts a 6-digit code or a recovery code."""
    p = st.session_state.get("_pending_admin")
    if not p or time.time() - p["t"] > CODE_WINDOW:
        st.session_state.pop("_pending_admin", None)
        return None, "That took too long. Enter the password again."
    wait = _wait_now()
    if wait:
        return None, locked_message(wait)
    if A.totp_locked():
        return None, ("Too many wrong codes in the last 24 hours, so code entry is locked. If this wasn't you, "
                      "someone has your admin password: change it. To unlock now: "
                      "fly ssh console -C \"python /app/manage.py clear-lockouts\"")
    code = (code or "").strip()
    if A.verify_totp(code):
        A.clear_totp_failures()
        _start("admin", via="password + 2FA code")
        return "admin", ""
    if len(code.replace("-", "")) >= 10 and A.use_recovery_code(code):
        A.clear_totp_failures()
        _start("admin", via=f"password + recovery code ({A.recovery_left()} left)")
        return "admin", ""
    n = A.record_totp_failure()
    if n in (3, A.TOTP_MAX_FAILS):
        try:
            import alerts
            ip, ua = browser.client_info()
            alerts.send("totp_failures", f"{n} wrong two-step codes in 24 hours AFTER a correct admin password "
                                         f"(latest from network {ip or 'unknown'}, {browser.short_ua(ua)}). If this "
                                         "wasn't you, someone knows your admin password: change ADMIN_PASSWORD now."
                                         + (" Code entry is now locked for 24 hours." if n >= A.TOTP_MAX_FAILS else ""),
                        force=True)
        except Exception as e:
            print(f"(2FA alert failed: {e})")
    return None, _fail("2FA code", "wrong two-step code", role_="admin")


def attempt_invite_link(code):
    wait = _wait_now(invite=True)
    if wait:
        return None, locked_message(wait)
    inv, why = A.find_invite(code)
    if inv:
        _start("guest", invite=inv, remember=True, via="invite link")
        return "guest", ""
    msg = _fail("invite link", why)
    if why != "unknown invite code":                  # revoked or expired: say so plainly
        msg = "This invite link no longer works. Ask the person who sent it for a new one."
    else:
        msg = "This invite link isn't valid. " + msg
    return None, msg


def logout(everywhere=False):
    sid = st.session_state.get("_sid")
    ip, ua = browser.client_info()
    if everywhere:
        n = A.end_all_sessions()
        A.log_event("sign out everywhere", True, role(), reason=f"{n} session(s) ended", ip=ip, ua=browser.short_ua(ua))
    elif sid:
        A.end_session(sid)
        A.log_event("sign-out", True, role(), guest_label(), ip=ip, ua=browser.short_ua(ua))
    browser.queue_cookie(A.COOKIE, None)
    for k in ("_role", "_fails", "_sid", "_label", "_pending_admin"):
        st.session_state.pop(k, None)
    st.session_state["_cookie_checked"] = True       # don't sign back in from the old cookie in this tab


def bootstrap():
    """Run at the top of every page draw: restore a remembered sign-in, follow an invite link, and
    end this session if it was revoked or signed out elsewhere."""
    slot = st.empty()            # always present, so the page layout below never shifts
    browser.emit(slot)
    if not enabled():
        return
    sid = st.session_state.get("_sid")
    if sid:
        rec, why = A.check_session(sid)
        if not rec:
            for k in ("_role", "_sid", "_label"):
                st.session_state.pop(k, None)
            browser.queue_cookie(A.COOKIE, None)
            st.session_state["_login_msg"] = f"You were signed out ({why})."
            browser.emit(slot)
    elif not st.session_state.get("_cookie_checked"):
        st.session_state["_cookie_checked"] = True
        csid = A.sid_from_cookie(browser.get_cookie(A.COOKIE))
        if csid:
            rec, why = A.check_session(csid)
            if rec and rec.get("role") == "admin":       # admins are never restored from a cookie
                A.end_session(csid)
                rec = None
            if rec:
                st.session_state.update({"_role": rec["role"], "_sid": csid,
                                         "_label": rec.get("label", "") if rec["role"] == "guest" else ""})
            else:
                browser.queue_cookie(A.COOKIE, None)
                browser.emit(slot)
    code = st.query_params.get("invite")
    if code:
        try:
            del st.query_params["invite"]
        except KeyError:
            pass
        if not role():
            who, msg = attempt_invite_link(code)
            if not who:
                st.session_state["_login_msg"] = msg
            else:
                st.rerun()


LOGIN_CSS = """<style>
[data-testid="stSidebar"],[data-testid="stSidebarCollapsedControl"],[data-testid="stExpandSidebarButton"]{display:none!important;}
header[data-testid="stHeader"]::before{display:none!important;}
.block-container{max-width:420px!important;padding-top:12vh!important;}
.login-mark{display:flex;align-items:center;gap:10px;justify-content:center;margin-bottom:6px;}
.login-mark img{width:34px;height:34px;}
.login-mark span{font-size:28px;font-weight:800;letter-spacing:-.03em;color:#131722;}
.login-sub{text-align:center;color:#6A6D78;font-size:14px;margin-bottom:22px;}
.st-key-login_box{border:1px solid #E0E3EB;border-radius:16px;padding:26px 24px 20px;background:#fff;}
.st-key-login_box input[type="password"],.st-key-login_box input[type="text"]{border-radius:999px!important;background:#F0F3FA!important;padding-left:18px!important;}
.st-key-login_box [data-baseweb="input"],.st-key-login_box [data-testid="stTextInputRootElement"]{border-radius:999px!important;border:1px solid transparent!important;background:#F0F3FA!important;}
.st-key-login_box [data-testid="stFormSubmitButton"] button{width:100%;background:#131722!important;border-color:#131722!important;color:#fff!important;border-radius:999px!important;}
.st-key-login_box [data-testid="stFormSubmitButton"] button:hover{background:#2A2E39!important;border-color:#2A2E39!important;}
.login-help{text-align:center;color:#9598A1;font-size:12.5px;margin-top:12px;}
.login-err{color:#F23645;font-size:13.5px;margin-top:4px;text-align:center;}
</style>"""


def login_screen(mark_svg_b64):
    """Draw the sign-in card. Returns only after a successful sign-in (otherwise st.stop())."""
    st.markdown(LOGIN_CSS, unsafe_allow_html=True)
    pending = st.session_state.get("_pending_admin")
    sub = "Enter the 6-digit code from your authenticator app." if pending else "Market news, analysed. Sign in to continue."
    st.markdown(f'<div class="login-mark"><img alt="" src="data:image/svg+xml;base64,{mark_svg_b64}"/>'
                f'<span>Catalyst</span></div><div class="login-sub">{sub}</div>', unsafe_allow_html=True)
    try:
        box = st.container(key="login_box")
    except TypeError:
        box = st.container()
    with box:
        if pending:
            with st.form("login_code", clear_on_submit=True, border=False):
                code = st.text_input("Code", placeholder="6-digit code or recovery code", label_visibility="collapsed",
                                     max_chars=20)
                ok = st.form_submit_button("Verify", type="primary", width="stretch")
            if ok:
                who, msg = attempt_code(code)
                if who:
                    st.rerun()
                st.session_state["_login_msg"] = msg
                if not st.session_state.get("_pending_admin"):
                    st.rerun()
            if st.button("Back", key="login_back", type="tertiary"):
                st.session_state.pop("_pending_admin", None)
                st.session_state.pop("_login_msg", None)
                st.rerun()
        else:
            with st.form("login", clear_on_submit=True, border=False):
                pw = st.text_input("Password", type="password", placeholder="Password or sign-in code",
                                   label_visibility="collapsed",
                                   help="Got an invite? Type the sign-in code from it, e.g. SAM-K7PQ-3XWM "
                                        "(capitals and dashes don't matter).")
                remember = st.checkbox("Remember me on this device for 30 days (guests only)",
                                       help="Admins always sign in with the password and code; that sign-in is "
                                            "never remembered.")
                ok = st.form_submit_button("Sign in", type="primary", width="stretch")
            if ok:
                who, msg = attempt(pw, remember)
                if who:
                    st.rerun()
                st.session_state["_login_msg"] = msg
        wait = _wait_now()
        msg = st.session_state.get("_login_msg", "")
        if wait and (not msg or msg.startswith("Too many")):
            msg = locked_message(wait)
        elif not wait and msg.startswith("Too many"):
            msg = ""
        if msg:
            st.markdown(f'<div class="login-err">{msg}</div>', unsafe_allow_html=True)
    st.stop()
