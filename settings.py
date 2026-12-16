"""Reads settings.yaml (the app's feature settings). Anything missing from the file uses the
default below, so an older or partly-edited settings.yaml never breaks the app."""
import copy

import yaml

from config import SETTINGS_FILE   # settings.yaml next to the code, or on the data volume

DEFAULTS = {
    "dedupe": {"enabled": True, "window_hours": 48, "similarity": 0.45},
    "screening": {
        "enabled": True,
        "min_words": 0,
        "skip_title_keywords": [],
        "skip_url_keywords": [],
        "skip_categories": [],
        "always_keep_keywords": [],
    },
    "batch": {"enabled": True, "size": 8, "short_article_chars": 4000},
    "briefing": {"enabled": True, "after_hour": 15, "top_n": 5, "lookback_hours": 24,
                 "save_to_archive": True},
    "watchlist": [],
    "sectors": {},
    "source_health": {"failing_scans": 3, "stale_days": 14},
    "prediction_check": {"enabled": True, "min_score": 3},
    "charts": {"enabled": True, "max_per_card": 3, "cache_minutes": 60},
    "dashboard": {"days": 120},
}

_cache = None


def _merge(base, extra):
    out = copy.deepcopy(base)
    for k, v in (extra or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        elif v is not None:
            out[k] = v
    return out


def load(reload=False):
    global _cache
    if _cache is not None and not reload:
        return _cache
    data = {}
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
    except FileNotFoundError:
        pass
    except Exception as e:  # a typo in settings.yaml must not stop a scan
        print(f"(settings.yaml could not be read, using defaults: {e})")
        data = {}
    _cache = _merge(DEFAULTS, data if isinstance(data, dict) else {})
    return _cache


def get(path, default=None):
    """get('dedupe.similarity') -> value (or default)."""
    cur = load()
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return default
        cur = cur[part]
    return cur
