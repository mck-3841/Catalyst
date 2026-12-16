"""Find a website's RSS/Atom feed (used by the Sources page and `python manage.py find-feed URL`).

It looks for feed links on the page, then tries common feed addresses, and prints the
feeds that actually work (with how many items and the newest date), plus a ready-to-paste
sources.yaml snippet.
"""
import re
import sys
import time
from urllib.parse import urljoin, urlparse

import feedparser

import netsafe

HEADERS = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/537.36 "
                         "(KHTML, like Gecko) Chrome/124 Safari/537.36",
           "Accept": "application/rss+xml, application/atom+xml, application/xml;q=0.9, text/html;q=0.8, */*;q=0.5"}
COMMON = ["feed/", "rss.xml", "rss", "feed", "feeds/news/", "index.xml", "atom.xml", "news/rss.xml",
          "rss/news", "feed.xml", "news/feed/", "?format=rss"]


def test_feed(url, timeout=20):
    """Return info dict if url is a working feed with at least 2 items, else None."""
    try:
        r = netsafe.get(url, headers=HEADERS, timeout=timeout, max_bytes=netsafe.FEED_MAX_BYTES)
    except Exception:                      # includes refused (non-public) addresses and oversized replies
        return None
    if r.status_code != 200:
        return None
    head = r.content[:3000].lower()
    if b"<html" in head and b"<rss" not in head and b"<feed" not in head and b"<rdf" not in head:
        return None
    f = feedparser.parse(r.content)
    entries = [e for e in f.entries if e.get("title") and e.get("link")]
    if len(entries) < 2:
        return None
    dates = [e.get("published_parsed") or e.get("updated_parsed") for e in entries]
    dates = [d for d in dates if d]
    recent = []
    for e in entries[:5]:
        d = e.get("published_parsed") or e.get("updated_parsed")
        recent.append({"title": e.title.strip()[:120], "date": time.strftime("%Y-%m-%d", d) if d else ""})
    return {"url": r.url or url, "items": len(entries), "title": f.feed.get("title", "").strip(),
            "newest": time.strftime("%Y-%m-%d", max(dates)) if dates else "no dates",
            "sample": entries[0].title.strip()[:90], "recent": recent}


def discover_links(page_url):
    """Feed links advertised in a page's HTML (<link rel="alternate" type="application/rss+xml">)."""
    try:
        r = netsafe.get(page_url, headers=HEADERS, timeout=20)
    except Exception:
        return []
    if r.status_code != 200:
        return []
    out = []
    for tag in re.findall(r"<link[^>]+>", r.text, re.I):
        if re.search(r"application/(rss|atom)\+xml", tag, re.I):
            m = re.search(r'href=["\']([^"\']+)', tag)
            if m:
                u = urljoin(r.url, m.group(1).replace("&amp;", "&"))
                if netsafe.is_http_url(u):
                    out.append(u)
    # also plain <a href> links that look like feeds
    for href in re.findall(r'href=["\']([^"\']+(?:rss|feed|atom)[^"\']*)["\']', r.text, re.I)[:15]:
        u = urljoin(r.url, href.replace("&amp;", "&"))
        if netsafe.is_http_url(u):
            out.append(u)
    seen, uniq = set(), []
    for u in out:
        if u not in seen:
            seen.add(u)
            uniq.append(u)
    return uniq


def normalize_url(url):
    url = (url or "").strip()
    if url and not re.match(r"^https?://", url, re.I):
        if re.match(r"^[a-z][a-z0-9+.-]*:", url, re.I):
            return ""                      # ftp:, file:, javascript: ... not allowed
        url = "https://" + url
    return url


def is_public_http_url(url):
    """True for an http(s) address whose host is on the public internet (see netsafe.py)."""
    return netsafe.is_public_http_url(url)


def find_feeds(page_url, max_tests=14, stop_after=None, include_self=False):
    """Working feeds found for a page. include_self=True also tests page_url itself (it may be a feed)."""
    candidates = ([page_url] if include_self else []) + discover_links(page_url)
    p = urlparse(page_url)
    roots = {page_url.rstrip("/") + "/", f"{p.scheme}://{p.netloc}/"}
    for root in roots:
        candidates += [urljoin(root, c) for c in COMMON]
    found, tried = [], set()
    for u in candidates:
        if u in tried or len(tried) >= max_tests:
            continue
        tried.add(u)
        info = test_feed(u)                  # netsafe.get checks every address and every redirect
        if info and info["url"] not in [f["url"] for f in found]:
            found.append(info)
            if stop_after and len(found) >= stop_after:
                break
    return found


def check_all():
    sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent))
    from config import load_sources
    srcs = load_sources(include_disabled=True)
    print(f"Testing {len(srcs)} feeds from sources.yaml ...\n")
    bad = 0
    for s in srcs:
        if s.get("kind"):                      # data source (API / listing page): run its own reader
            import apisources
            try:
                got = apisources.fetch(s)
                print(f"  OK   [{'on ' if s['enabled'] else 'off'}] {s['name']}: {len(got)} items now")
            except apisources.SourceSkipped as e:
                print(f"  --   [{'on ' if s['enabled'] else 'off'}] {s['name']}: skipped ({e})")
            except Exception as e:
                bad += 1
                print(f"  FAIL [{'on ' if s['enabled'] else 'off'}] {s['name']}: {e}")
            continue
        info = test_feed(s["feed_url"])
        flag = "on " if s["enabled"] else "off"
        if info:
            print(f"  OK   [{flag}] {s['name']}: {info['items']} items, newest {info['newest']}")
        else:
            bad += 1
            print(f"  FAIL [{flag}] {s['name']}: {s['feed_url']}")
    print(f"\n{len(srcs) - bad} working, {bad} not working.")
    print("Tip: a FAIL marked [off] that now shows OK can be switched on with  enabled: true")
