"""Reads settings from .env and sources.yaml. You normally don't edit this file."""
import os
from pathlib import Path

import yaml
from dotenv import load_dotenv

APP_DIR = Path(__file__).resolve().parent
load_dotenv(APP_DIR / ".env")

# Where your data lives. Run locally: the database is data/news.db, logs/ and
# briefings/ sit in the app folder, and settings.yaml / sources.yaml are next to the code.
# On a server (Fly.io) set CATALYST_DATA_DIR=/data and everything lives on the persistent volume:
#   /data/news.db, /data/logs, /data/briefings, /data/settings.yaml, /data/sources.yaml
_DATA_ENV = os.getenv("CATALYST_DATA_DIR", "").strip()
if _DATA_ENV:
    DATA_DIR = Path(os.path.expanduser(_DATA_ENV)).resolve()
    DB_PATH = DATA_DIR / "news.db"
    LOG_DIR = DATA_DIR / "logs"
    BRIEFINGS_DIR = DATA_DIR / "briefings"
    SETTINGS_FILE = DATA_DIR / "settings.yaml"
    SOURCES_FILE = DATA_DIR / "sources.yaml"
else:
    DATA_DIR = APP_DIR / "data"
    DB_PATH = DATA_DIR / "news.db"
    LOG_DIR = APP_DIR / "logs"
    BRIEFINGS_DIR = APP_DIR / "briefings"
    SETTINGS_FILE = APP_DIR / "settings.yaml"
    SOURCES_FILE = APP_DIR / "sources.yaml"


def _pos_int(v):
    try:
        return max(0, min(int(v), 365))
    except (TypeError, ValueError):
        return 0


def _get(name, default=""):
    val = os.getenv(name, default)
    if val is None:
        return default
    return val.split(" #")[0].strip()


def _int(name, default):
    try:
        return int(_get(name, str(default)))
    except ValueError:
        return default


def _float(name, default):
    try:
        return float(_get(name, str(default)))
    except ValueError:
        return default


API_KEY = _get("API_KEY")
BASE_URL = _get("BASE_URL") or None
MODEL = _get("MODEL") or "gpt-4o-mini"
EMBED_MODEL = _get("EMBED_MODEL")
MAX_NEW_ITEMS = _int("MAX_NEW_ITEMS", 60)
MAX_PER_SOURCE = _int("MAX_PER_SOURCE", 5)
MAX_DATA_ITEMS = _int("MAX_DATA_ITEMS", 40)     # extra per-scan allowance for data sources (SEC, BLS, FRED, EIA, Treasury)
MAX_AGE_DAYS = _int("MAX_AGE_DAYS", 7)
MAX_AGE_DAYS_RESEARCH = _int("MAX_AGE_DAYS_RESEARCH", 30)
MAX_ARTICLE_CHARS = _int("MAX_ARTICLE_CHARS", 6000)
MAX_OUTPUT_TOKENS = max(500, _int("MAX_OUTPUT_TOKENS", 12000))   # ceiling for one AI reply (reasoning included)
RECHECK_DAYS = _int("RECHECK_DAYS", 7)
RECHECK_PAGES = _int("RECHECK_PAGES", 15)
STORY_SIMILARITY = _float("STORY_SIMILARITY", 0.40)

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124 Safari/537.36 NewsImpactApp/1.0"
)



def has_api_key():
    return bool(API_KEY) and not API_KEY.startswith("sk-...") and not API_KEY.startswith("xai-...")


def load_sources(include_disabled=False):
    """Return the list of sources from sources.yaml (with defaults filled in)."""
    with open(SOURCES_FILE, encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    out = []
    for s in data.get("sources") or []:
        if not s or not s.get("feed_url") or not s.get("name"):
            continue
        if not include_disabled and str(s.get("enabled", True)).lower() in ("false", "no", "0"):
            continue
        t = str(s.get("type", "news")).strip().lower()
        kind = str(s.get("kind") or "").strip().lower()
        try:
            max_items = int(s.get("max_items") or 0)
        except (TypeError, ValueError):
            max_items = 0
        out.append({
            "name": str(s["name"]).strip(),
            "kind": kind,                      # "" = ordinary RSS/Atom feed; otherwise a data source (apisources.py)
            "stale_days": _pos_int(s.get("stale_days")),   # per-source "gone quiet" limit for Source health (0 = default)
            "max_items": max(0, min(max_items, 50)),   # per-scan cap for this source (0 = the global MAX_PER_SOURCE)
            "category": str(s.get("category", "Uncategorized")).strip(),
            "type": "research" if t.startswith("res") else "news",
            "feed_url": str(s["feed_url"]).strip(),
            "paywalled": bool(s.get("paywalled", False)),
            "enabled": str(s.get("enabled", True)).lower() not in ("false", "no", "0"),
        })
    return out
