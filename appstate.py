"""Small admin settings saved on the data disk (/data/admin_settings.json on Fly, data/ locally).

Holds the AI spending cap, AI prices, alert options and the last backup's status. Changed from the
admin Settings page; you never need to edit it by hand. Writes are atomic and file-locked.
"""
import fcntl
import json
import os
import tempfile
from contextlib import contextmanager

import config

FILE = config.DATA_DIR / "admin_settings.json"

DEFAULTS = {
    "budget": {
        "monthly_cap": 5.0,            # dollars per calendar month (Eastern time); 0 = no cap
        "daily_cap": 0.0,              # dollars per day; 0 = no daily cap
        # grok-3-mini list prices, dollars per 1 million tokens. Checked Dec 10, 2026 (third-party
        # trackers quoting xAI; xAI's own model page no longer lists grok-3-mini). Edit on the Settings page.
        "price_input": 0.30,
        "price_output": 0.50,
        "price_cached": 0.075,
        "prices_checked": "2026-12-10",
        "override_once": False,        # "Allow one scan over the cap"
    },
    "alerts": {"new_admin_device": True},
    "backup": {"last": None},
}


@contextmanager
def _locked():
    FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(str(FILE) + ".lock", "a+") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)


def _read():
    try:
        with open(FILE, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _merge(defaults, data):
    out = {}
    for k, v in defaults.items():
        if isinstance(v, dict):
            out[k] = _merge(v, data.get(k) if isinstance(data.get(k), dict) else {})
        else:
            out[k] = data.get(k, v)
    for k, v in data.items():
        if k not in out:
            out[k] = v
    return out


def load():
    return _merge(DEFAULTS, _read())


def get(path, default=None):
    cur = load()
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return default
        cur = cur[part]
    return cur


def update(path, value):
    """Set one value, e.g. update("budget.monthly_cap", 8.0)."""
    with _locked():
        data = _read()
        cur = data
        parts = path.split(".")
        for part in parts[:-1]:
            if not isinstance(cur.get(part), dict):
                cur[part] = {}
            cur = cur[part]
        cur[parts[-1]] = value
        fd, tmp = tempfile.mkstemp(dir=str(FILE.parent), prefix=".admin_settings-", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, sort_keys=True)
        os.replace(tmp, FILE)
