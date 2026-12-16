"""Sign-in data for Catalyst, kept on the data disk in <data>/auth/ (on Fly.io: /data/auth/).

  invites.json      personal guest invites: label, note, expiry, use count, last use, and a keyed hash of each
                    invite's personal sign-in code (e.g. SAM-K7PQ-3XWM). The invite CODE is
                    stored only as a SHA-256 hash, so it can't be read back (copy the link when you make it).
  sessions.json     who is signed in (random session ids; "Remember me" cookies point at these)
  totp.json         two-step sign-in seed + hashed recovery codes (file mode 600, never backed up)
  devices.json      fingerprints of devices that have signed in as admin (for "new device" alerts)
  activity.jsonl    sign-in log (rotated at about 1 MB; one older file is kept)
  session_secret    random key for signing cookies, used only if the SESSION_SECRET secret isn't set

Everything is plain Python and JSON. Writes are file-locked and atomic.
"""
import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import tempfile
import time
from contextlib import contextmanager
from datetime import date, datetime
from zoneinfo import ZoneInfo

import config

ET = ZoneInfo("America/New_York")
AUTH_DIR = config.DATA_DIR / "auth"
INVITES = AUTH_DIR / "invites.json"
SESSIONS = AUTH_DIR / "sessions.json"
TOTP = AUTH_DIR / "totp.json"
DEVICES = AUTH_DIR / "devices.json"
ACTIVITY = AUTH_DIR / "activity.jsonl"
SECRET_FILE = AUTH_DIR / "session_secret"
ACTIVITY_MAX = 1_000_000

REMEMBER_DAYS = 30        # guests only: admins are never remembered
PLAIN_HOURS = 12          # a sign-in without "Remember me" (every admin sign-in) lasts this long at most


# ---------------------------------------------------------------- files
@contextmanager
def _lock():
    AUTH_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(AUTH_DIR, 0o700)
    except OSError:
        pass
    with open(AUTH_DIR / ".lock", "a+") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)


def _read(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _write(path, data, mode=0o600):
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix="." + path.name, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def now():
    return time.time()


def et_text(ts):
    try:
        return datetime.fromtimestamp(float(ts), ET).strftime("%a %b %-d, %Y %-I:%M %p %Z")
    except (TypeError, ValueError, OSError):
        return ""


def sha(text):
    return hashlib.sha256((text or "").strip().encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- secret + fingerprints
def secret():
    env = (os.getenv("SESSION_SECRET") or "").strip()
    if env:
        return env.encode("utf-8")
    with _lock():
        if SECRET_FILE.exists():
            return SECRET_FILE.read_bytes().strip()
        val = secrets.token_hex(32).encode()
        SECRET_FILE.write_bytes(val)
        os.chmod(SECRET_FILE, 0o600)
        return val


def fingerprint(value):
    """Short keyed fingerprint of a password (changes when the password changes)."""
    return hmac.new(secret(), ("fp:" + (value or "")).encode("utf-8"), hashlib.sha256).hexdigest()[:20]


def admin_fp():
    return fingerprint(os.getenv("ADMIN_PASSWORD", "").strip())


MIN_GUEST_LEN = 10        # on a server, a shorter GUEST_PASSWORD is ignored (it could be guessed)


def _on_server():
    return bool(os.getenv("FLY_APP_NAME")) or os.getenv("CATALYST_REQUIRE_LOGIN", "").strip().lower() in ("1", "true", "yes")


def guest_password():
    """The shared guest password, or '' when unset or (on a server) shorter than MIN_GUEST_LEN."""
    pw = os.getenv("GUEST_PASSWORD", "").strip()
    return "" if _on_server() and len(pw) < MIN_GUEST_LEN else pw


def guest_fp():
    return fingerprint(guest_password())


def totp_fp():
    t = _read(TOTP, {})
    return t.get("id", "") if t.get("enabled") else ""


# ---------------------------------------------------------------- invites
def list_invites():
    return _read(INVITES, {"invites": []}).get("invites", [])


# Personal sign-in codes: each invite also gets a short code to type on the sign-in page, e.g. SAM-K7PQ-3XWM.
# The name part only makes it recognisable; the security is in the 8 random characters (40 bits, and every wrong
# try counts against the sign-in lockouts). Typing is forgiving: case, spaces and dashes don't matter, and O/0, I/L/1
# are treated as the same. Only a keyed hash is stored (HMAC with SESSION_SECRET), so the codes can't be worked out
# from invites.json or a backup without the secret, which is never backed up.
CODE_CHARS = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"           # Crockford base32: no I, L, O, U
_CODE_MAP = str.maketrans({"O": "0", "I": "1", "L": "1", "U": "V"})


def normalise_login_code(text):
    s = re.sub(r"[\s\-_.]+", "", str(text or "")).upper().translate(_CODE_MAP)
    return s if re.fullmatch(r"[0-9A-Z]{8,20}", s) else ""


def _login_hash(normalised):
    return hmac.new(secret(), ("login:" + normalised).encode("utf-8"), hashlib.sha256).hexdigest()


def _code_prefix(label):
    word = re.sub(r"[^A-Za-z]", "", (str(label or "").split() or ["Guest"])[0])[:10].upper()
    return word if len(word) >= 2 else "GUEST"


def make_login_code(label):
    """(code to show once, hash to store)."""
    rand = "".join(secrets.choice(CODE_CHARS) for _ in range(8))
    code = f"{_code_prefix(label)}-{rand[:4]}-{rand[4:]}"
    return code, _login_hash(normalise_login_code(code))


def create_invite(label, expires=None, note=""):
    """Returns (invite, link_code, login_code). Both codes are shown once; only hashes are kept."""
    code = secrets.token_urlsafe(18)
    label = (label or "").strip()[:80] or "Guest"
    login_code, login_hash = make_login_code(label)
    inv = {"id": secrets.token_hex(6), "label": label,
           "note": (note or "").strip()[:300], "hash": sha(code), "login_hash": login_hash, "created": now(),
           "expires": expires.isoformat() if isinstance(expires, date) else (expires or None),
           "revoked": None, "uses": 0, "last_used": None}
    with _lock():
        data = _read(INVITES, {"invites": []})
        data.setdefault("invites", []).append(inv)
        _write(INVITES, data)
    return inv, code, login_code


def new_login_code(inv_id):
    """Give an invite a new personal sign-in code (the old code stops working; the link is unchanged).
    Returns the new code, or None if there is no such active invite."""
    cur = get_invite(inv_id)
    if not cur:
        return None
    code, h = make_login_code(cur["label"])        # before taking the lock: secret() may need the lock itself
    with _lock():
        data = _read(INVITES, {"invites": []})
        for inv in data.get("invites", []):
            if inv["id"] == inv_id and invite_state(inv) == "active":
                inv["login_hash"] = h
                _write(INVITES, data)
                return code
    return None


def invite_state(inv):
    if inv.get("revoked"):
        return "revoked"
    if inv.get("expires"):
        try:
            if date.fromisoformat(inv["expires"]) < datetime.now(ET).date():
                return "expired"
        except ValueError:
            pass
    return "active"


def find_invite(code):
    """(invite or None, reason) for an invite LINK code or a personal SIGN-IN code.
    Constant-time comparison against every stored hash."""
    h = sha(code)
    norm = normalise_login_code(code)
    lh = _login_hash(norm) if norm else "-"
    hit = None
    for inv in list_invites():
        if hmac.compare_digest(h, inv.get("hash", "")):
            hit = inv
        if hmac.compare_digest(lh, inv.get("login_hash") or "x"):
            hit = inv
    if hit is None:
        return None, "unknown invite code"
    st = invite_state(hit)
    if st != "active":
        return None, f"invite {st} ({hit['label']})"
    return hit, ""


def get_invite(inv_id):
    for inv in list_invites():
        if inv["id"] == inv_id:
            return inv
    return None


def record_invite_use(inv_id):
    with _lock():
        data = _read(INVITES, {"invites": []})
        for inv in data.get("invites", []):
            if inv["id"] == inv_id:
                inv["uses"] = int(inv.get("uses") or 0) + 1
                inv["last_used"] = now()
        _write(INVITES, data)


def revoke_invite(inv_id):
    """Revoke an invite and end every session that used it. Returns the number of sessions ended."""
    with _lock():
        data = _read(INVITES, {"invites": []})
        for inv in data.get("invites", []):
            if inv["id"] == inv_id and not inv.get("revoked"):
                inv["revoked"] = now()
        _write(INVITES, data)
        sess = _read(SESSIONS, {})
        gone = [k for k, v in sess.items() if v.get("invite_id") == inv_id]
        for k in gone:
            sess.pop(k, None)
        _write(SESSIONS, sess)
    return len(gone)


def delete_invite(inv_id):
    with _lock():
        data = _read(INVITES, {"invites": []})
        data["invites"] = [i for i in data.get("invites", []) if i["id"] != inv_id]
        _write(INVITES, data)
        sess = _read(SESSIONS, {})
        for k in [k for k, v in sess.items() if v.get("invite_id") == inv_id]:
            sess.pop(k, None)
        _write(SESSIONS, sess)


# ---------------------------------------------------------------- sessions
def create_session(role, invite_id=None, remember=False, label="", device=""):
    if role == "admin":
        remember = False
    sid = secrets.token_urlsafe(24)
    rec = {"role": role, "invite_id": invite_id, "label": label, "created": now(), "last_seen": now(),
           "expires": now() + (REMEMBER_DAYS * 86400 if remember else PLAIN_HOURS * 3600),
           "remember": bool(remember), "device": device,
           "pw": admin_fp() if role == "admin" else (guest_fp() if not invite_id else ""),
           "totp": totp_fp() if role == "admin" else ""}
    with _lock():
        sess = _read(SESSIONS, {})
        for k in [k for k, v in sess.items() if v.get("expires", 0) < now()]:
            sess.pop(k, None)                       # tidy up expired ones
        sess[sid] = rec
        _write(SESSIONS, sess)
    return sid


def check_session(sid):
    """(session dict or None, reason). Ends sessions whose password, invite or 2FA changed."""
    if not sid:
        return None, "no session"
    rec = _read(SESSIONS, {}).get(sid)
    if not rec:
        return None, "signed out (session ended)"
    if rec.get("expires", 0) < now():
        return None, "session expired"
    if rec["role"] == "admin":
        if rec.get("remember"):                   # made by an older version that let admins be remembered
            return None, "admin sign-ins are no longer remembered"
        if not os.getenv("ADMIN_PASSWORD", "").strip() or rec.get("pw") != admin_fp():
            return None, "admin password changed"
        if rec.get("totp", "") != totp_fp():
            return None, "two-step sign-in was changed"
    elif rec.get("invite_id"):
        inv = get_invite(rec["invite_id"])
        if not inv or invite_state(inv) != "active":
            return None, "invite revoked or expired"
    else:
        if not guest_password() or rec.get("pw") != guest_fp():
            return None, "guest password changed"
    if now() - rec.get("last_seen", 0) > 600:        # note activity at most every 10 minutes
        with _lock():
            sess = _read(SESSIONS, {})
            if sid in sess:
                sess[sid]["last_seen"] = now()
                _write(SESSIONS, sess)
    return rec, ""


def end_session(sid):
    with _lock():
        sess = _read(SESSIONS, {})
        sess.pop(sid, None)
        _write(SESSIONS, sess)


def end_all_sessions():
    with _lock():
        n = len(_read(SESSIONS, {}))
        _write(SESSIONS, {})
    return n


def sessions():
    return {k: v for k, v in _read(SESSIONS, {}).items() if v.get("expires", 0) >= now()}


# ---------------------------------------------------------------- cookies
COOKIE = "catalyst_session"


def cookie_value(sid):
    sig = hmac.new(secret(), ("cookie:" + sid).encode(), hashlib.sha256).hexdigest()[:32]
    return f"{sid}.{sig}"


def sid_from_cookie(value):
    if not value or "." not in value:
        return None
    sid, sig = value.rsplit(".", 1)
    good = hmac.new(secret(), ("cookie:" + sid).encode(), hashlib.sha256).hexdigest()[:32]
    return sid if hmac.compare_digest(sig, good) else None


# ---------------------------------------------------------------- two-step sign-in (TOTP)
def totp_enabled():
    return bool(_read(TOTP, {}).get("enabled"))


def _recovery_hash(code):
    return sha("rc:" + code.replace("-", "").replace(" ", "").lower())


def new_recovery_codes(n=10):
    return [f"{secrets.token_hex(2)}-{secrets.token_hex(2)}-{secrets.token_hex(2)}" for _ in range(n)]


def enable_totp(seed, codes):
    with _lock():
        _write(TOTP, {"enabled": True, "seed": seed, "id": secrets.token_hex(6), "created": now(),
                      "recovery": [_recovery_hash(c) for c in codes], "last_step": 0})


def replace_recovery_codes(codes):
    with _lock():
        t = _read(TOTP, {})
        t["recovery"] = [_recovery_hash(c) for c in codes]
        _write(TOTP, t)


def recovery_left():
    return len(_read(TOTP, {}).get("recovery", []))


def verify_totp(code):
    """True for a correct 6-digit code (30-second steps, one step of clock drift allowed, no reuse)."""
    import pyotp
    code = "".join(ch for ch in (code or "") if ch.isdigit())
    if len(code) != 6:
        return False
    with _lock():
        t = _read(TOTP, {})
        if not t.get("enabled"):
            return False
        totp = pyotp.TOTP(t["seed"])
        step_now = int(now() // 30)
        for step in (step_now - 1, step_now, step_now + 1):
            if step > int(t.get("last_step", 0)) and hmac.compare_digest(totp.at(step * 30), code):
                t["last_step"] = step
                _write(TOTP, t)
                return True
    return False


def use_recovery_code(code):
    h = _recovery_hash(code or "")
    with _lock():
        t = _read(TOTP, {})
        rec = t.get("recovery", [])
        for i, x in enumerate(rec):
            if hmac.compare_digest(x, h):
                rec.pop(i)
                t["recovery"] = rec
                _write(TOTP, t)
                return True
    return False


def check_code_against_seed(seed, code):
    import pyotp
    code = "".join(ch for ch in (code or "") if ch.isdigit())
    return len(code) == 6 and pyotp.TOTP(seed).verify(code, valid_window=1)


def reset_totp():
    """Turn two-step sign-in off and sign every admin out (used by manage.py reset-2fa and the Access page)."""
    with _lock():
        TOTP.unlink(missing_ok=True)
        sess = _read(SESSIONS, {})
        for k in [k for k, v in sess.items() if v.get("role") == "admin"]:
            sess.pop(k, None)
        _write(SESSIONS, sess)


# ---------------------------------------------------------------- devices
def device_id(ua, ip_coarse):
    return sha(f"{(ua or '')[:200]}|{ip_coarse or ''}")[:16]


def note_admin_device(dev):
    """True if this device has not signed in as admin before (the very first device doesn't count)."""
    with _lock():
        d = _read(DEVICES, {"admin": {}})
        known = d.setdefault("admin", {})
        first_ever = not known
        new = dev not in known
        known[dev] = now()
        _write(DEVICES, d)
    return new and not first_ever


def known_admin_device(dev):
    return dev in _read(DEVICES, {"admin": {}}).get("admin", {})


# ---------------------------------------------------------------- wrong two-step codes
TOTP_FAILS = AUTH_DIR / "totp_failures.json"
TOTP_FAIL_WINDOW = 24 * 3600
TOTP_MAX_FAILS = 20          # wrong codes (after a correct password) in 24 hours, then code entry is locked


def totp_failures():
    t = now()
    return [x for x in _read(TOTP_FAILS, []) if isinstance(x, (int, float)) and t - x < TOTP_FAIL_WINDOW]


def record_totp_failure():
    """Remember one wrong code. Returns how many there were in the last 24 hours."""
    with _lock():
        fails = totp_failures() + [now()]
        _write(TOTP_FAILS, fails)
    return len(fails)


def clear_totp_failures():
    with _lock():
        TOTP_FAILS.unlink(missing_ok=True)


def totp_locked():
    return len(totp_failures()) >= TOTP_MAX_FAILS


# ---------------------------------------------------------------- activity log
def log_event(event, ok, role="", label="", reason="", ip="", ua=""):
    rec = {"ts": now(), "event": event, "ok": bool(ok), "role": role or "", "label": label or "",
           "reason": (reason or "")[:200], "ip": ip or "", "ua": (ua or "")[:160]}
    try:
        with _lock():
            if ACTIVITY.exists() and ACTIVITY.stat().st_size > ACTIVITY_MAX:
                os.replace(ACTIVITY, str(ACTIVITY) + ".1")
            with open(ACTIVITY, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec) + "\n")
            os.chmod(ACTIVITY, 0o600)
    except OSError as e:
        print(f"(could not write the sign-in log: {e})")
    print(f"[auth] {event} {'ok' if ok else 'FAILED'} role={role} {label} {reason} ip={ip}", flush=True)


def read_events(limit=5000):
    out = []
    for p in (str(ACTIVITY) + ".1", str(ACTIVITY)):
        try:
            with open(p, encoding="utf-8") as f:
                for line in f:
                    try:
                        out.append(json.loads(line))
                    except ValueError:
                        pass
        except OSError:
            pass
    return out[-limit:][::-1]
