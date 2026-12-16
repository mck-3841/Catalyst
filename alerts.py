"""Instant email alerts (Resend, or any SMTP server). With no email settings, alerts are only logged.

Secrets / environment variables:
  RESEND_API_KEY   your Resend API key (re_...)            ALERT_EMAIL  where alerts go
  ALERT_FROM       sender; default "Catalyst <onboarding@resend.dev>". Resend's shared test sender
                   only delivers to the email address your Resend account was created with, so use
                   that same address as ALERT_EMAIL (or verify your own domain in Resend).
  SMTP_HOST, SMTP_PORT (587), SMTP_USER, SMTP_PASSWORD, SMTP_FROM   optional instead of Resend
  ALERTS_DRY_RUN=1 log alerts without sending (used for testing)
  RESEND_API_URL   override the Resend address (testing only)

The same alert (same kind) is sent at most once an hour. Everything is also written to
logs/alerts.log and printed (so `fly logs` shows it).
"""
import fcntl
import json
import os
import smtplib
import time
from datetime import datetime
from email.message import EmailMessage
from zoneinfo import ZoneInfo

import requests

import config

STATE = config.DATA_DIR / "alerts_state.json"
LOG = config.LOG_DIR / "alerts.log"
ET = ZoneInfo("America/New_York")
MIN_GAP = 3600

KINDS = {
    "test": "Test alert",
    "scan_failed": "A scan failed",
    "archive_failed": "Archive push to GitHub failed",
    "backup_failed": "Nightly backup failed",
    "login_burst": "Many failed sign-ins",
    "login_pause": "Sign-in paused (too many wrong passwords)",
    "budget_80": "AI spending reached 80% of the cap",
    "budget_100": "AI spending cap reached; analysis paused",
    "usage_record_failed": "Could not record AI usage",
    "new_admin_device": "Admin sign-in from a new device",
    "token_expiring": "GitHub token expires soon",
    "token_failed": "GitHub token is not working",
    "disk_low": "The data disk is nearly full",
    "totp_failures": "Wrong two-step codes after a correct admin password",
}


def _env(name, default=""):
    return (os.getenv(name) or default).strip()


def transport():
    if _env("ALERTS_DRY_RUN").lower() in ("1", "true", "yes"):
        return "dry-run"
    if _env("RESEND_API_KEY") and _env("ALERT_EMAIL"):
        return "resend"
    if _env("SMTP_HOST") and _env("ALERT_EMAIL"):
        return "smtp"
    return "log"


def describe():
    t = transport()
    to = _env("ALERT_EMAIL")
    return {"resend": f"Email through Resend to {to}", "smtp": f"Email through SMTP ({_env('SMTP_HOST')}) to {to}",
            "dry-run": "Dry run: alerts are logged, not sent (ALERTS_DRY_RUN)",
            "log": "Not set up: alerts are only logged (set RESEND_API_KEY and ALERT_EMAIL)"}[t]


def _log(line):
    stamp = datetime.now(ET).strftime("%Y-%m-%d %H:%M:%S %Z")
    msg = f"[alert {stamp}] {line}"
    print(msg, flush=True)
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        if LOG.exists() and LOG.stat().st_size > 1_000_000:
            os.replace(LOG, str(LOG) + ".1")
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(msg + "\n")
    except OSError:
        pass


def _claim(kind, force):
    """True if this kind may be sent now (and records it). File-locked so processes don't race."""
    try:
        STATE.parent.mkdir(parents=True, exist_ok=True)
        with open(STATE, "a+", encoding="utf-8") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            f.seek(0)
            try:
                data = json.loads(f.read() or "{}")
            except ValueError:
                data = {}
            now = time.time()
            if not force and now - float(data.get(kind, 0)) < MIN_GAP:
                return False
            _claim.previous = data.get(kind)
            data[kind] = now
            f.seek(0)
            f.truncate()
            f.write(json.dumps(data))
            return True
    except OSError:
        return True


def _release(kind):
    """Undo _claim for this kind (the alert was not actually sent)."""
    try:
        with open(STATE, "a+", encoding="utf-8") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            f.seek(0)
            try:
                data = json.loads(f.read() or "{}")
            except ValueError:
                data = {}
            prev = getattr(_claim, "previous", None)
            if prev is None:
                data.pop(kind, None)
            else:
                data[kind] = prev
            f.seek(0)
            f.truncate()
            f.write(json.dumps(data))
    except OSError:
        pass


def recent(limit=20):
    try:
        lines = LOG.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    return lines[-limit:][::-1]


def _send_resend(subject, text):
    url = _env("RESEND_API_URL", "https://api.resend.com/emails")
    r = requests.post(url, timeout=20,
                      headers={"Authorization": f"Bearer {_env('RESEND_API_KEY')}", "Content-Type": "application/json"},
                      json={"from": _env("ALERT_FROM", "Catalyst <onboarding@resend.dev>"),
                            "to": [_env("ALERT_EMAIL")], "subject": subject, "text": text})
    if r.status_code >= 300:
        try:
            why = r.json().get("message") or r.text
        except ValueError:
            why = r.text
        raise RuntimeError(f"Resend said HTTP {r.status_code}: {str(why)[:200]}")
    return "sent (Resend id " + str((r.json() or {}).get("id", "?")) + ")"


def _send_smtp(subject, text):
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = _env("SMTP_FROM") or _env("SMTP_USER")
    msg["To"] = _env("ALERT_EMAIL")
    msg.set_content(text)
    with smtplib.SMTP(_env("SMTP_HOST"), int(_env("SMTP_PORT", "587")), timeout=20) as s:
        s.starttls()
        if _env("SMTP_USER"):
            s.login(_env("SMTP_USER"), _env("SMTP_PASSWORD"))
        s.send_message(msg)
    return "sent (SMTP)"


def send(kind, detail="", force=False):
    """Send one alert. Returns (sent_or_logged: bool, message). Never raises."""
    title = KINDS.get(kind, kind)
    if not _claim(kind, force):
        _log(f"{kind}: suppressed (already sent within the hour) | {detail[:300]}")
        return False, "Already sent within the last hour, so not sent again."
    stamp = datetime.now(ET).strftime("%a %b %-d, %Y %-I:%M %p %Z")
    app = _env("APP_URL") or (f"https://{_env('FLY_APP_NAME')}.fly.dev" if _env("FLY_APP_NAME") else "")
    subject = f"Catalyst: {title}"
    text = (f"{title}\n\n{detail}\n\nTime: {stamp}\n" + (f"Open Catalyst: {app}\n" if app else "")
            + "\nThis is an automatic alert from your Catalyst app. The same alert is sent at most once an hour.")
    t = transport()
    try:
        if t == "resend":
            status = _send_resend(subject, text)
        elif t == "smtp":
            status = _send_smtp(subject, text)
        else:
            status = "logged only (" + ("dry run" if t == "dry-run" else "no email settings") + ")"
        _log(f"{kind}: {status} | {detail[:300]}")
        return True, status
    except Exception as e:
        _release(kind)                  # a failed send must not block the next try for an hour
        _log(f"{kind}: SEND FAILED ({e}) | {detail[:300]}")
        return False, f"Sending failed: {e}"
