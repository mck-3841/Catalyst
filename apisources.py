"""Data sources that are not ordinary RSS feeds: government data APIs, the SEC's live 8-K list and one
website listing page. Each one is turned into the same "entry" dictionaries a feed produces
(guid, title, link, published, summary), so the rest of the app (screening, AI analysis, cards, source health,
archive) treats them like any other item.

A source opts in with a `kind:` line in sources.yaml (see sources.yaml: "DATA SOURCES"). What each kind
reads is fixed in this file; nothing in sources.yaml can point the server at another address.

Safety rules:
  * Every request goes through netsafe (public hosts only, redirects re-checked, size and time limits) AND
    every hop, redirects included, must be to a host on ALLOWED_HOSTS below.
  * API keys (FRED_API_KEY, EIA_API_KEY, BLS_API_KEY) are read from the environment only (Fly secrets). They are
    never written to files, and every error message is scrubbed of them before it can reach a log or the
    Source health page.
  * A source whose key is missing is skipped quietly (SourceSkipped): no error, no failure count.
"""
import calendar
import html as _html
import json
from pathlib import Path
import os
import re
import threading
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
from urllib.parse import quote, urlencode, urljoin, urlparse

import netsafe

ALLOWED_HOSTS = {
    "www.federalregister.gov", "federalregister.gov",
    "www.sec.gov", "sec.gov",
    "api.fiscaldata.treasury.gov",
    "api.bls.gov",
    "api.stlouisfed.org",
    "api.eia.gov",
    "budgetlab.yale.edu",
    "www.jchs.harvard.edu", "jchs.harvard.edu",
    "ideas.repec.org",
    "finnhub.io",                                   # earnings calendar (econcal.py, optional key)
}
KEY_VARS = ("FRED_API_KEY", "EIA_API_KEY", "BLS_API_KEY", "FINNHUB_API_KEY")
_KEY_PARAM = re.compile(r"((?:api[_-]?key|registrationkey|token)=)[^&\s'\"]+", re.I)


class ApiError(Exception):
    """A data source failed. The message has already been scrubbed of keys."""


class SourceSkipped(Exception):
    """The source is switched on but can't run (for example its API key isn't set). Not a failure."""


# ------------------------------------------------------------------ helpers
def redact(text):
    """Remove API keys from any text (URLs with ?api_key=..., or the key values themselves)."""
    text = _KEY_PARAM.sub(r"\1***", str(text))
    for var in KEY_VARS:
        val = os.getenv(var, "").strip()
        if len(val) >= 6:
            text = text.replace(val, "***")
    return text


def _env(name):
    return (os.getenv(name) or "").split(" #")[0].strip()


def contact():
    """Contact address for polite User-Agents (the SEC requires one). SEC_CONTACT_EMAIL, else ALERT_EMAIL."""
    return _env("SEC_CONTACT_EMAIL") or _env("ALERT_EMAIL")


def user_agent():
    c = contact()
    return f"Catalyst/1.0 ({c})" if c else "Catalyst/1.0"


# Hosts whose firewall refuses requests that claim to be a web browser (a "Mozilla/..." User-Agent) but
# accepts an honest program name. bankofcanada.ca answers 403 "Access Denied" to the browser-like agent and
# 200 to "Catalyst/1.0" (checked Dec 11, 2026).
HONEST_UA_HOSTS = ("bankofcanada.ca",)


FEED_ACCEPT = "application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.1"

# Header profiles the automatic fallback tries, in order. "hybrid" is the app's historical
# browser-like agent (config.USER_AGENT); "honest" is the plain program name "Catalyst/1.0".
# Some firewalls (Akamai, CloudFront) refuse one and accept the other, and which one they accept
# differs by site: eia.gov, fdic.gov, bls.gov and fred.stlouisfed.org refuse the hybrid agent,
# while mining.com refuses the honest one (checked Dec 25, 2026). Trying both means a host that
# starts filtering one of them keeps working without adding it to HONEST_UA_HOSTS.
UA_PROFILES = ("hybrid", "honest")

# Statuses that usually mean "this client was refused" rather than "the feed is gone".
_REFUSED_STATUSES = (401, 403, 406, 409)   # 429/503 left out: rate limits, and a second try would add to them

_PROFILE_LOCK = threading.Lock()
_PROFILE_MEM = {}          # host -> profile that last worked (kept for this process)
_PROFILE_FILE = "ua_profiles.json"   # same map, saved in the data folder so restarts keep it


def headers_for(url, profile=None, expect_feed=False):
    """Headers for a download.

    profile=None keeps the old behaviour: sec.gov and HONEST_UA_HOSTS get the honest
    "Catalyst/1.0" agent, everything else gets the app's normal agent. profile="hybrid" or
    profile="honest" forces that profile (used by the fallback in get_with_fallback)."""
    import config
    host = (urlparse(url).hostname or "").lower()
    if profile is None:
        if host == "sec.gov" or host.endswith(".sec.gov"):
            return {"User-Agent": user_agent(), "Accept-Encoding": "gzip, deflate"}
        if any(host == h or host.endswith("." + h) for h in HONEST_UA_HOSTS):
            return {"User-Agent": user_agent()}
        return {"User-Agent": config.USER_AGENT}
    if profile == "honest":
        h = {"User-Agent": user_agent()}
        if expect_feed:
            h["Accept"] = FEED_ACCEPT
        if host == "sec.gov" or host.endswith(".sec.gov"):
            h["Accept-Encoding"] = "gzip, deflate"
        return h
    return {"User-Agent": config.USER_AGENT}


def _profile_path():
    import config
    return Path(config.DATA_DIR) / _PROFILE_FILE


def _load_profiles():
    """Remembered profile per host. A missing or unreadable file just means nothing is remembered."""
    global _PROFILE_MEM
    with _PROFILE_LOCK:
        if _PROFILE_MEM:
            return dict(_PROFILE_MEM)
        try:
            data = json.loads(_profile_path().read_text(encoding="utf-8"))
            if isinstance(data, dict):
                _PROFILE_MEM = {str(k): v for k, v in data.items() if v in UA_PROFILES}
        except (OSError, ValueError):
            pass
        return dict(_PROFILE_MEM)


def _default_profile(host):
    if any(host == h or host.endswith("." + h) for h in HONEST_UA_HOSTS):
        return "honest"
    return UA_PROFILES[0]


def _remember_profile(host, profile):
    """Remember only non-default UA choices per host so arbitrary article sites don't bloat ua_profiles.json.
    If a previously overridden host works with its default again, drop the override.
    File writes run under _PROFILE_LOCK so parallel feed workers never clobber the temp file."""
    if not host:
        return
    default = _default_profile(host)
    with _PROFILE_LOCK:
        if profile == default:
            if host not in _PROFILE_MEM:
                return
            del _PROFILE_MEM[host]
        else:
            if _PROFILE_MEM.get(host) == profile:
                return
            _PROFILE_MEM[host] = profile
        snapshot = dict(_PROFILE_MEM)
        try:
            path = _profile_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(json.dumps(snapshot, indent=1, sort_keys=True), encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            pass                               # remembering is an optimisation; never fail a download over it


def _is_sec(host):
    return host == "sec.gov" or host.endswith(".sec.gov")


def _profile_order(url):
    host = (urlparse(url).hostname or "").lower()
    if _is_sec(host):
        return host, ["honest"]                # SEC asks for an honest agent with contact details
    order = list(UA_PROFILES)
    remembered = _load_profiles().get(host)
    if remembered in order:
        order.remove(remembered)
        order.insert(0, remembered)
    elif _default_profile(host) == "honest":
        order = ["honest", "hybrid"]
    return host, order


def _looks_like_feed(r):
    head = r.content[:1500].lstrip().lower()
    if head.startswith(b"\xef\xbb\xbf"):
        head = head[3:].lstrip()
    return any(tag in head for tag in (b"<rss", b"<feed", b"<rdf:rdf"))


def _looks_like_html(r):
    ct = (r.headers.get("content-type") or "").lower()
    head = r.content[:1500].lstrip().lower()
    return "html" in ct or head.startswith(b"<!doctype html") or head.startswith(b"<html")


def _refused(r, expect_feed):
    """True when the answer looks like a bot/WAF refusal that another header profile might get past."""
    if r.status_code in _REFUSED_STATUSES:
        return True
    if expect_feed and r.status_code < 400 and not _looks_like_feed(r):
        # 200/202 with an HTML challenge, interstitial or "page not found" instead of the feed
        final = (r.url or "").lower()
        if _looks_like_html(r) or "not-found" in final or "maintenance" in final:
            return True
    return False


def get_with_fallback(url, timeout=25, max_bytes=5 * 1024 * 1024, allowed_hosts=None, expect_feed=False):
    """GET through netsafe, trying the other header profile when the first is refused.

    Every attempt is a normal netsafe.get call, so the SSRF checks, per-hop redirect checks,
    size caps, allowed_hosts and the total deadline all still apply; the attempts share one
    60-second deadline. The profile that worked is remembered per host (memory + data folder),
    so later scans start with it and don't trigger the refusal again.
    Returns the response (the last one if every profile was refused). Raises only if every
    attempt raised (for example a timeout on each profile); then the first error is raised."""
    import time
    import requests
    host, order = _profile_order(url)
    end = time.monotonic() + netsafe.DEFAULT_DEADLINE
    last_resp, first_err = None, None
    for i, profile in enumerate(order):
        remaining = end - time.monotonic()
        if remaining <= 1:
            break
        try:
            r = netsafe.get(url, headers=headers_for(url, profile, expect_feed=expect_feed), timeout=timeout, max_bytes=max_bytes,
                            deadline=remaining, allowed_hosts=allowed_hosts)
        except (netsafe.UnsafeURL, netsafe.TooLarge):
            raise                              # safety refusals are never retried
        except requests.RequestException as e:
            # timeouts / dropped connections can also be a silent bot block (e.g. FRED blog)
            if first_err is None:
                first_err = e
            continue
        last_resp = r
        if not _refused(r, expect_feed):
            if not _is_sec(host):
                _remember_profile(host, profile)
            return r
    if last_resp is not None:
        return last_resp
    raise first_err


def _check_host(url):
    host = (urlparse(url).hostname or "").lower()
    if host not in ALLOWED_HOSTS:
        raise ApiError(f"host not on the data-source allowlist: {host}")


def _get(url, max_bytes=5 * 1024 * 1024, timeout=25, headers=None):
    _check_host(url)
    try:
        r = netsafe.get(url, headers=headers or {"User-Agent": user_agent()}, timeout=timeout, max_bytes=max_bytes,
                        allowed_hosts=ALLOWED_HOSTS)
        if r.status_code >= 400:
            raise ApiError(f"HTTP {r.status_code} from {urlparse(url).hostname}")
        return r
    except ApiError:
        raise
    except Exception as e:                              # includes requests errors that contain the URL
        raise ApiError(redact(f"{e.__class__.__name__}: {e}")[:300])


def _get_json(url, **kw):
    r = _get(url, **kw)
    try:
        return json.loads(r.content.decode("utf-8", errors="replace"))
    except ValueError:
        raise ApiError(f"{urlparse(url).hostname} did not return JSON")


def _num(v):
    try:
        if v is None or str(v).strip() in ("", ".", "null", "NaN"):
            return None
        return float(str(v).replace(",", ""))
    except ValueError:
        return None


def _utc(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _date_iso(d, hour=12):
    return f"{d}T{hour:02d}:00:00Z"


def _pct_change(new, old):
    if new is None or old in (None, 0):
        return None
    return (new / old - 1.0) * 100.0


def _nice_date(d):
    return datetime.strptime(d, "%Y-%m-%d").strftime("%b %-d, %Y")


def _year_before(d):
    """Same date a year earlier (Feb 29 -> Feb 28)."""
    try:
        return d.replace(year=d.year - 1)
    except ValueError:
        return d.replace(year=d.year - 1, day=28)


def _entry(guid, title, link, summary, published=None, **extra):
    e = {"guid": guid, "title": title, "link": link, "published": published, "summary": summary,
         "no_article": True}
    e.update(extra)
    return e


# ------------------------------------------------------------------ SEC EDGAR: live 8-K filings
SEC_ATOM = ("https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type=8-K&company=&dateb=&owner=include"
            "&count=100&start={start}&output=atom")
SEC_TICKERS = "https://www.sec.gov/files/company_tickers.json"
SEC_PAGES = 5                 # 5 x 100 filings = roughly the last 1.5 days of 8-Ks
SEC_MAX_AGE_HOURS = 36
# Item codes: what each one is, and how much it is worth an AI call.
SEC_ITEMS = {
    "1.01": "Entry into a Material Definitive Agreement",
    "1.02": "Termination of a Material Definitive Agreement",
    "2.01": "Completion of Acquisition or Disposition of Assets",
    "2.02": "Results of Operations and Financial Condition",
    "2.05": "Costs Associated with Exit or Disposal Activities",
    "2.06": "Material Impairments",
    "4.01": "Changes in Registrant's Certifying Accountant",
    "4.02": "Non-Reliance on Previously Issued Financial Statements",
    "5.02": "Departure or Appointment of Directors or Officers",
    "7.01": "Regulation FD Disclosure",
    "8.01": "Other Events",
}
SEC_HIGH = {"1.01", "1.02", "2.01", "2.02", "2.05", "2.06", "4.01", "4.02"}
SEC_MID = {"5.02"}
SEC_LOW = {"7.01", "8.01"}         # too generic on their own: only for the watchlist and well-known companies
_tickers_cache = {"at": 0.0, "map": {}}


def _sec_ticker_map():
    """{CIK (int): ticker} for companies listed on a US exchange (the SEC's own list), cached for a day."""
    import time
    if _tickers_cache["map"] and time.time() - _tickers_cache["at"] < 86400:
        return _tickers_cache["map"]
    data = _get_json(SEC_TICKERS, headers=headers_for(SEC_TICKERS), max_bytes=8 * 1024 * 1024)
    out = {}
    for row in (data.values() if isinstance(data, dict) else data):
        try:
            out.setdefault(int(row["cik_str"]), str(row["ticker"]).upper())
        except (KeyError, TypeError, ValueError):
            continue
    if not out:
        raise ApiError("the SEC ticker list was empty")
    _tickers_cache.update(at=time.time(), map=out)
    return out


def _known_tickers():
    """Tickers worth a closer look: the settings.yaml watchlist plus the well-known companies the app knows."""
    import tickers as T
    known = set(T.COMPANIES.values())
    try:
        import settings as S
        for w in S.load().get("watchlist") or []:
            if isinstance(w, dict) and w.get("ticker"):
                known.add(str(w["ticker"]).upper())
    except Exception:
        pass
    return known


_SEC_TITLE = re.compile(r"^(8-K\S*)\s*-\s*(.+?)\s*\((\d{4,10})\)\s*\((?:Filer|Subject|Issuer)[^)]*\)\s*$", re.I)


def _sec_parse_entries(content):
    import feedparser
    parsed = feedparser.parse(content)
    out = []
    for e in parsed.entries:
        m = _SEC_TITLE.match(e.get("title", "").strip())
        if not m or m.group(1).upper() != "8-K":        # plain 8-K only (not 8-K/A amendments)
            continue
        summary = e.get("summary", "") or ""
        text = _html.unescape(re.sub(r"<[^>]+>", " ", re.sub(r"(?i)<br\s*/?>", "\n", _html.unescape(summary))))
        items = re.findall(r"Item\s+(\d\.\d{2})", text)
        upd = e.get("updated_parsed")
        out.append({
            "company": re.sub(r"\s+", " ", m.group(2)).strip(),
            "cik": int(m.group(3)),
            "items": list(dict.fromkeys(items)),
            "link": e.get("link", ""),
            "acc": (re.search(r"accession-number=([\d-]+)", e.get("id", "")) or [None, e.get("id", "")])[1],
            "updated": datetime.fromtimestamp(calendar.timegm(upd), tz=timezone.utc) if upd else None,
        })
    return out


def _sec_title_case(name):
    return name.title() if name.isupper() else name


def _sec_filing_text(index_url, items):
    """Plain text of the start of the 8-K itself (from the Item heading on), or '' if anything goes wrong."""
    try:
        idx = _get(index_url, headers=headers_for(index_url), max_bytes=1024 * 1024).text
        m = re.search(r'href="((?:/ix\?doc=)?/Archives/edgar/data/[^"]+?\.htm)"', idx, re.I)
        if not m:
            return ""
        path = m.group(1).replace("/ix?doc=", "")
        doc_url = urljoin("https://www.sec.gov", path)
        doc = _get(doc_url, headers=headers_for(doc_url), max_bytes=3 * 1024 * 1024).text
        doc = re.sub(r"(?is)<(script|style|head)\b.*?</\1>", " ", doc)
        doc = re.sub(r"(?i)</(p|div|tr|br|li|h\d)>|<br\s*/?>", "\n", doc)
        text = re.sub(r"[ \t\xa0]+", " ", _html.unescape(re.sub(r"<[^>]+>", " ", doc)))
        text = re.sub(r"\s*\n\s*", "\n", text).strip()
        starts = [mm.start() for mm in re.finditer(r"(?im)^\s*Item\s+(\d\.\d{2})", text)]
        body = ""
        for s in starts:
            if re.match(r"(?i)\s*Item\s+(\d\.\d{2})", text[s:s + 20]).group(1) in items:
                body = text[s:]
                break
        body = (body or text)[:3500]
        return re.sub(r"\s+", " ", body).strip()
    except Exception:
        return ""


def sec_8k(source):
    if not contact():
        raise ApiError("SEC requires contact details in the User-Agent: set ALERT_EMAIL (or SEC_CONTACT_EMAIL)")
    tmap = _sec_ticker_map()
    known = _known_tickers()
    cutoff = datetime.now(timezone.utc) - timedelta(hours=SEC_MAX_AGE_HOURS)
    filings, seen = [], set()
    for page in range(SEC_PAGES):
        url = SEC_ATOM.format(start=page * 100)
        rows = _sec_parse_entries(_get(url, headers=headers_for(url), max_bytes=4 * 1024 * 1024).content)
        for r in rows:
            if r["acc"] in seen:
                continue
            seen.add(r["acc"])
            filings.append(r)
        times = [r["updated"] for r in rows if r["updated"]]
        if len(rows) < 20 or (times and max(times) < cutoff) or (times and min(times) < cutoff):
            break
    entries = []
    for r in filings:
        if r["updated"] and r["updated"] < cutoff:
            continue
        tick = tmap.get(r["cik"])
        if not tick:
            continue                               # not listed on a US exchange: nothing the app can price
        codes = set(r["items"])
        is_known = tick in known
        if codes & SEC_HIGH:
            prio = 3 if is_known else 2
        elif codes & SEC_MID:
            prio = 3 if is_known else 1
        elif codes & SEC_LOW and is_known:
            prio = 3
        else:
            continue
        shown = [c for c in r["items"] if c in SEC_ITEMS]
        what = "; ".join(f"Item {c} {SEC_ITEMS[c]}" for c in shown[:3])
        name = _sec_title_case(r["company"])
        title = f"{name} ({tick}) files 8-K: {what}"
        filed = r["updated"].astimezone(timezone.utc).strftime("%Y-%m-%d") if r["updated"] else ""
        summary = (f"{name} (ticker ${tick}) filed a Form 8-K{' on ' + filed if filed else ''} reporting: {what}. "
                   f"Source: SEC EDGAR.")
        entries.append(_entry(f"sec-8k:{r['acc']}", title, r["link"], summary,
                              published=_utc(r["updated"]) if r["updated"] else None, priority=prio,
                              body_fn=(lambda u=r["link"], it=tuple(shown): _sec_filing_text(u, it)),
                              no_article=False))
    return entries


# ------------------------------------------------------------------ Treasury Fiscal Data
TREAS = "https://api.fiscaldata.treasury.gov/services/api/fiscal_service/"


def _treas(path, **params):
    url = TREAS + path + "?" + urlencode(params, safe=":,()")
    data = _get_json(url)
    if not isinstance(data, dict) or "data" not in data:
        raise ApiError("unexpected answer from the Treasury Fiscal Data API")
    return data["data"]


AUCTION_LOOKBACK_DAYS = 14


def treasury_auctions(source):
    since = (date.today() - timedelta(days=AUCTION_LOOKBACK_DAYS)).isoformat()
    rows = _treas("v1/accounting/od/auctions_query", sort="-auction_date", **{"page[size]": 100},
                  filter=f"auction_date:gte:{since}")
    out = []
    for r in rows:
        stype = (r.get("security_type") or "").strip()
        if stype not in ("Note", "Bond", "TIPS", "FRN"):          # skip the many weekly bill auctions
            continue
        y = _num(r.get("high_yield")) or _num(r.get("high_investment_rate")) or _num(r.get("high_discnt_rate"))
        btc = _num(r.get("bid_to_cover_ratio"))
        if y is None or btc is None:
            continue                                  # announced, not yet auctioned
        term = (r.get("security_term") or "").strip()
        reopen = (r.get("reopening") or "").strip().lower() == "yes"
        label = f"{term} {'TIPS' if stype == 'TIPS' else 'FRN' if stype == 'FRN' else stype}"
        offer = _num(r.get("offering_amt"))
        accepted = _num(r.get("total_accepted")) or _num(r.get("comp_accepted"))
        ind, dire, comp = (_num(r.get("indirect_bidder_accepted")), _num(r.get("direct_bidder_accepted")),
                           _num(r.get("comp_accepted")))
        parts = [f"The U.S. Treasury auctioned {('$%.0f billion of ' % (offer / 1e9)) if offer else ''}{label}"
                 f"{' (reopening)' if reopen else ''} on {_nice_date(r['auction_date'])}.",
                 f"High yield {y:.3f}%, bid-to-cover ratio {btc:.2f}."]
        low = _num(r.get("low_yield"))
        if low is not None:
            parts.append(f"Low yield {low:.3f}%.")
        if comp and ind is not None and dire is not None:
            parts.append(f"Indirect bidders took {ind / comp * 100:.1f}% and direct bidders {dire / comp * 100:.1f}% "
                         "of the competitive awards.")
        if accepted:
            parts.append(f"Total accepted: ${accepted / 1e9:.1f} billion.")
        parts.append("Source: U.S. Treasury, Fiscal Data (Treasury Securities Auctions Data).")
        title = f"Treasury {label} auction: high yield {y:.3f}%, bid-to-cover {btc:.2f}"
        out.append(_entry(f"treasury-auction:{r.get('cusip')}:{r['auction_date']}", title,
                          "https://fiscaldata.treasury.gov/datasets/treasury-securities-auctions-data/"
                          f"?cusip={quote(str(r.get('cusip')))}&auction={r['auction_date']}",
                          " ".join(parts), published=_date_iso(r["auction_date"], 18)))
    return out


def treasury_debt(source):
    """One item per week (the last published day of each week, shown once that week has ended or on its Friday)."""
    rows = _treas("v2/accounting/od/debt_to_penny", sort="-record_date", **{"page[size]": 30})
    by_week = {}
    for r in rows:
        d = datetime.strptime(r["record_date"], "%Y-%m-%d").date()
        by_week.setdefault(d.isocalendar()[:2], []).append((d, r))
    weeks = sorted(by_week, reverse=True)
    this_week = date.today().isocalendar()[:2]
    out = []
    last_per_week = {w: max(by_week[w], key=lambda x: x[0]) for w in weeks}
    for i, w in enumerate(weeks[:-1]):                  # the oldest week in the sample has no week before it
        d, r = last_per_week[w]
        if w == this_week and d.weekday() != 4:
            continue
        total = _num(r.get("tot_pub_debt_out_amt"))
        prev_total = _num(last_per_week[weeks[i + 1]][1].get("tot_pub_debt_out_amt"))
        if total is None:
            continue
        pub, intra = _num(r.get("debt_held_public_amt")), _num(r.get("intragov_hold_amt"))
        parts = [f"Total public debt outstanding was ${total / 1e12:.3f} trillion on {_nice_date(r['record_date'])}."]
        if prev_total:
            dlt = (total - prev_total) / 1e9
            parts.append(f"That is a change of {'+' if dlt >= 0 else '-'}${abs(dlt):,.0f} billion from a week earlier.")
        if pub is not None and intra is not None:
            parts.append(f"Debt held by the public: ${pub / 1e12:.2f} trillion; intragovernmental holdings: "
                         f"${intra / 1e12:.2f} trillion.")
        try:
            yago = _treas("v2/accounting/od/debt_to_penny", sort="-record_date", **{"page[size]": 1},
                          filter=f"record_date:lte:{_year_before(d).isoformat()}")
            yt = _num(yago[0].get("tot_pub_debt_out_amt")) if yago else None
            if yt:
                parts.append(f"Up {(total / yt - 1) * 100:.1f}% from a year earlier.")
        except ApiError:
            pass
        parts.append("Source: U.S. Treasury, Fiscal Data (Debt to the Penny).")
        title = f"U.S. national debt: ${total / 1e12:.2f} trillion outstanding as of {_nice_date(r['record_date'])}"
        out.append(_entry(f"treasury-debt:{w[0]}-W{w[1]:02d}", title,
                          f"https://fiscaldata.treasury.gov/datasets/debt-to-the-penny/?as_of={r['record_date']}",
                          " ".join(parts), published=_date_iso(r["record_date"], 21)))
        if len(out) >= 2:
            break
    return out


def treasury_rates(source):
    """Monthly average interest rates on Treasury debt: one item per month."""
    descs = "Treasury Bills,Treasury Notes,Treasury Bonds,Total Interest-bearing Debt"
    rows = _treas("v2/accounting/od/avg_interest_rates", sort="-record_date", **{"page[size]": 40},
                  filter=f"security_desc:in:({descs})")
    by_date = {}
    for r in rows:
        v = _num(r.get("avg_interest_rate_amt"))
        if v is not None:
            by_date.setdefault(r["record_date"], {})[r["security_desc"]] = v
    dates = sorted(by_date, reverse=True)
    out = []
    for i, d in enumerate(dates[:-1][:2]):
        cur, prev = by_date[d], by_date[dates[i + 1]]
        bits = []
        for k, label in (("Treasury Bills", "Bills"), ("Treasury Notes", "Notes"), ("Treasury Bonds", "Bonds"),
                         ("Total Interest-bearing Debt", "all interest-bearing debt")):
            if k in cur:
                ch = f" ({cur[k] - prev[k]:+.3f} pt from the month before)" if k in prev else ""
                bits.append(f"{label} {cur[k]:.3f}%{ch}")
        month = datetime.strptime(d, "%Y-%m-%d").strftime("%B %Y")
        head = f"Average interest rate on Treasury debt, {month}: " + ", ".join(bits[:3])
        summary = (f"Average interest rates the U.S. Treasury pays on its marketable debt at the end of {month}: "
                   + "; ".join(bits) + ". Source: U.S. Treasury, Fiscal Data (Average Interest Rates).")
        out.append(_entry(f"treasury-rates:{d}", head,
                          f"https://fiscaldata.treasury.gov/datasets/average-interest-rates-treasury-securities/?as_of={d}",
                          summary, published=_date_iso(d, 21)))
    return out


# ------------------------------------------------------------------ BLS
BLS_V1 = "https://api.bls.gov/publicAPI/v1/timeseries/data/"
BLS_V2 = "https://api.bls.gov/publicAPI/v2/timeseries/data/"
BLS_SERIES = [
    # label, short, kind, series for month-over-month (SA), series for year-over-year
    dict(short="CPI (all items)", long="Consumer Price Index for all urban consumers, all items", kind="index",
         mom="CUSR0000SA0", yoy="CUUR0000SA0"),
    dict(short="Core CPI", long="Consumer Price Index excluding food and energy", kind="index",
         mom="CUSR0000SA0L1E", yoy="CUUR0000SA0L1E"),
    dict(short="Unemployment rate", long="Civilian unemployment rate", kind="rate", mom="LNS14000000", yoy=None),
    dict(short="Nonfarm payrolls", long="Total nonfarm payroll employment", kind="jobs",
         mom="CES0000000001", yoy=None),
    dict(short="Average hourly earnings", long="Average hourly earnings of all employees, total private",
         kind="wage", mom="CES0500000003", yoy="CES0500000003"),
    dict(short="PPI final demand", long="Producer Price Index for final demand", kind="index",
         mom="WPSFD4", yoy="WPSFD4"),
]


def _bls_fetch(ids):
    key = _env("BLS_API_KEY")
    year = date.today().year
    body = {"seriesid": ids, "startyear": str(year - 2), "endyear": str(year)}
    url = BLS_V2 if key else BLS_V1
    if key:
        body["registrationkey"] = key            # in the request body, never in a URL
    _check_host(url)
    try:
        r = netsafe.post(url, body, headers={"User-Agent": user_agent()}, timeout=30, max_bytes=5 * 1024 * 1024,
                         allowed_hosts=ALLOWED_HOSTS)
        if r.status_code >= 400:
            raise ApiError(f"HTTP {r.status_code} from api.bls.gov")
        data = json.loads(r.content.decode("utf-8", errors="replace"))
    except ApiError:
        raise
    except Exception as e:
        raise ApiError(redact(f"{e.__class__.__name__}: {e}")[:300])
    if data.get("status") != "REQUEST_SUCCEEDED":
        raise ApiError(redact("BLS: " + "; ".join(data.get("message") or [str(data.get("status"))]))[:300])
    out = {}
    for s in (data.get("Results") or {}).get("series") or []:
        pts = {}
        for p in s.get("data") or []:
            if re.fullmatch(r"M(0[1-9]|1[0-2])", p.get("period", "")):
                v = _num(p.get("value"))
                if v is not None:
                    pts[(int(p["year"]), p["period"])] = (v, p.get("periodName", ""),
                                                          any((f or {}).get("code") == "P" for f in p.get("footnotes") or []))
        out[s["seriesID"]] = pts
    return out


def _prev_month(y, p):
    m = int(p[1:]) - 1
    return (y, f"M{m:02d}") if m >= 1 else (y - 1, "M12")


def bls(source):
    ids = sorted({x for s in BLS_SERIES for x in (s["mom"], s["yoy"]) if x})
    data = _bls_fetch(ids)
    out = []
    for s in BLS_SERIES:
        prim = data.get(s["yoy"] or s["mom"]) or {}
        if not prim:
            continue
        y, p = max(prim, key=lambda k: (k[0], k[1]))
        cur, mname, prelim = prim[(y, p)]
        label = f"{mname} {y}"
        mom_pts = data.get(s["mom"]) or {}
        pm = _prev_month(y, p)
        mom_prev = mom_pts.get(pm)
        mom_cur = mom_pts.get((y, p))
        yoy_pts = data.get(s["yoy"]) if s["yoy"] else None
        yoy_prev = (yoy_pts or {}).get((y - 1, p))
        facts = []
        if s["kind"] == "rate":
            prev = mom_prev[0] if mom_prev else None
            title = f"Unemployment rate {label}: {cur:.1f}%" + (
                f" ({'up' if cur > prev else 'down' if cur < prev else 'unchanged'}"
                f"{'' if cur == prev else ' from ' + format(prev, '.1f') + '%'})" if prev is not None else "")
            facts.append(f"The U.S. unemployment rate was {cur:.1f}% in {label}"
                         + (f", versus {prev:.1f}% the month before." if prev is not None else "."))
        elif s["kind"] == "jobs":
            prev = mom_prev[0] if mom_prev else None
            ch = (cur - prev) if prev is not None else None
            title = f"Nonfarm payrolls {label}: " + (f"{ch:+,.0f} thousand jobs" if ch is not None else f"{cur / 1000:.1f} million")
            facts.append(f"Total nonfarm payroll employment was {cur / 1000:,.1f} million in {label}"
                         + (f", a change of {ch:+,.0f} thousand jobs from the month before." if ch is not None else "."))
        else:
            m = _pct_change(mom_cur[0], mom_prev[0]) if (mom_cur and mom_prev) else None
            yy = _pct_change(cur, yoy_prev[0]) if yoy_prev else None
            bits = []
            if m is not None:
                bits.append(f"{m:+.1f}% m/m")
            if yy is not None:
                bits.append(f"{yy:+.1f}% y/y")
            if s["kind"] == "wage":
                title = f"Average hourly earnings {label}: ${cur:.2f}" + (", " + ", ".join(bits) if bits else "")
                facts.append(f"{s['long']} were ${cur:.2f} in {label}.")
            else:
                title = f"{s['short']} {label}" + (": " + ", ".join(bits) if bits else f": index {cur:.3f}")
                facts.append(f"The {s['long']} stood at {cur:.3f} in {label}.")
            if m is not None:
                facts.append(f"Month-over-month change: {m:+.2f}% (seasonally adjusted).")
            if yy is not None:
                facts.append(f"Year-over-year change: {yy:+.2f}%.")
        if prelim:
            facts.append("The figure is preliminary and may be revised.")
        facts.append("Source: U.S. Bureau of Labor Statistics.")
        sid = s["yoy"] or s["mom"]
        out.append(_entry(f"bls:{s['short']}:{y}-{p}", title,
                          f"https://data.bls.gov/timeseries/{sid}?bls_period={y}{p}", " ".join(facts)))
    return out


# ------------------------------------------------------------------ FRED
FRED_OBS = "https://api.stlouisfed.org/fred/series/observations"


def _fred_obs(series, limit=8):
    key = _env("FRED_API_KEY")
    url = FRED_OBS + "?" + urlencode({"series_id": series, "api_key": key, "file_type": "json",
                                       "sort_order": "desc", "limit": limit})
    data = _get_json(url)
    out = []
    for o in data.get("observations") or []:
        v = _num(o.get("value"))
        if v is not None:
            out.append((o["date"], v))
    return out                                          # newest first


def fred(source):
    if not _env("FRED_API_KEY"):
        raise SourceSkipped("FRED_API_KEY is not set (add it with: fly secrets set FRED_API_KEY=...)")
    out = []
    # Treasury yields: one item on days when the 10-year moved 8 basis points or more, or the 2s10s curve flipped sign.
    d10, d2, spr = _fred_obs("DGS10"), _fred_obs("DGS2"), _fred_obs("T10Y2Y")
    if len(d10) >= 2 and spr:
        (dt, v), (_, pv) = d10[0], d10[1]
        m2, ms = dict(d2), dict(spr)
        s_now, s_prev = ms.get(dt), (spr[1][1] if len(spr) > 1 else None)
        flipped = s_now is not None and s_prev is not None and (s_now < 0) != (s_prev < 0)
        if abs(v - pv) >= 0.08 or flipped:
            bits = [f"10-year Treasury yield {v:.2f}% ({(v - pv) * 100:+.0f} basis points on the day)"]
            if dt in m2:
                bits.append(f"2-year yield {m2[dt]:.2f}%")
            if s_now is not None:
                bits.append(f"10-year minus 2-year spread {s_now * 100:+.0f} basis points")
            title = f"Treasury yields {_nice_date(dt)}: 10-year {v:.2f}% ({(v - pv) * 100:+.0f} bp)"
            if flipped:
                title += (", yield curve " + ("inverts" if s_now < 0 else "un-inverts"))
            out.append(_entry(f"fred:yields:{dt}", title, f"https://fred.stlouisfed.org/series/DGS10?obs={dt}",
                              "; ".join(bits) + ". Source: Federal Reserve Bank of St. Louis (FRED), "
                              "constant-maturity Treasury yields."))
    # High-yield bond spread: only on a 15 basis point daily move.
    hy = _fred_obs("BAMLH0A0HYM2")
    if len(hy) >= 2 and abs(hy[0][1] - hy[1][1]) >= 0.15:
        (dt, v), (_, pv) = hy[0], hy[1]
        out.append(_entry(f"fred:hyspread:{dt}",
                          f"High-yield bond spread {_nice_date(dt)}: {v:.2f}% ({(v - pv) * 100:+.0f} bp)",
                          f"https://fred.stlouisfed.org/series/BAMLH0A0HYM2?obs={dt}",
                          f"The ICE BofA US High Yield option-adjusted spread was {v:.2f} percentage points on "
                          f"{_nice_date(dt)}, {(v - pv) * 100:+.0f} basis points from the previous day. A wider spread "
                          "means investors demand more to hold risky corporate debt. Source: FRED."))
    # Slower series: one item per new observation.
    ff = _fred_obs("FEDFUNDS", 3)
    if len(ff) >= 2:
        (dt, v), (_, pv) = ff[0], ff[1]
        month = datetime.strptime(dt, "%Y-%m-%d").strftime("%B %Y")
        out.append(_entry(f"fred:FEDFUNDS:{dt}",
                          f"Effective federal funds rate {month}: {v:.2f}% ({v - pv:+.2f} pt from the month before)",
                          f"https://fred.stlouisfed.org/series/FEDFUNDS?obs={dt}",
                          f"The monthly average effective federal funds rate was {v:.2f}% in {month}, versus {pv:.2f}% "
                          "the month before. Source: Board of Governors of the Federal Reserve System via FRED."))
    mg = _fred_obs("MORTGAGE30US", 3)
    if len(mg) >= 2:
        (dt, v), (_, pv) = mg[0], mg[1]
        out.append(_entry(f"fred:MORTGAGE30US:{dt}",
                          f"30-year mortgage rate, week of {_nice_date(dt)}: {v:.2f}% ({v - pv:+.2f} pt)",
                          f"https://fred.stlouisfed.org/series/MORTGAGE30US?obs={dt}",
                          f"Freddie Mac's Primary Mortgage Market Survey put the average 30-year fixed mortgage rate at "
                          f"{v:.2f}% for the week of {_nice_date(dt)}, versus {pv:.2f}% the week before. Source: Freddie "
                          "Mac via FRED."))
    return out


# ------------------------------------------------------------------ EIA
EIA = "https://api.eia.gov/v2/"
EIA_SERIES = [
    dict(route="petroleum/stoc/wstk", series="WCESTUS1", scale=1000.0, unit="million barrels", nd=1, kind="stock",
         name="U.S. commercial crude oil inventories (excluding the Strategic Petroleum Reserve)",
         short="U.S. crude oil inventories", link="https://www.eia.gov/petroleum/supply/weekly/"),
    dict(route="natural-gas/pri/fut", series="RNGWHHD", scale=1.0, unit="dollars per million Btu", nd=2, kind="price",
         name="Henry Hub natural gas spot price", short="Henry Hub natural gas spot price",
         link="https://www.eia.gov/dnav/ng/hist/rngwhhdw.htm"),
    dict(route="petroleum/pri/gnd", series="EMM_EPMR_PTE_NUS_DPG", scale=1.0, unit="dollars per gallon", nd=3,
         kind="price", name="U.S. regular gasoline retail price", short="U.S. regular gasoline price",
         link="https://www.eia.gov/petroleum/gasdiesel/"),
]


def _eia_obs(spec, limit=3):
    key = _env("EIA_API_KEY")
    params = [("api_key", key), ("frequency", "weekly"), ("data[0]", "value"),
              ("facets[series][]", spec["series"]), ("sort[0][column]", "period"), ("sort[0][direction]", "desc"),
              ("length", str(limit))]
    data = _get_json(EIA + spec["route"] + "/data/?" + urlencode(params))
    rows = ((data.get("response") or {}).get("data")) or []
    out = []
    for r in rows:
        v = _num(r.get("value"))
        if v is not None and r.get("period"):
            out.append((r["period"], v / spec["scale"]))
    return out


def eia(source):
    if not _env("EIA_API_KEY"):
        raise SourceSkipped("EIA_API_KEY is not set (add it with: fly secrets set EIA_API_KEY=...)")
    out = []
    for spec in EIA_SERIES:
        obs = _eia_obs(spec)
        if len(obs) < 2:
            continue
        (dt, v), (_, pv) = obs[0], obs[1]
        nd = spec["nd"]
        week = _nice_date(dt)
        if spec["kind"] == "stock":
            word = "rose" if v > pv else "fell" if v < pv else "were unchanged"
            title = (f"{spec['short']} {word}{'' if v == pv else ' %.1f million barrels' % abs(v - pv)} to "
                     f"{v:.{nd}f} million barrels, week ended {week}")
            summary = (f"{spec['name']} were {v:.{nd}f} million barrels in the week ended {week}, "
                       f"{v - pv:+.{nd}f} million barrels from the previous week. Source: U.S. Energy Information "
                       "Administration, Weekly Petroleum Status Report.")
        else:
            pc = _pct_change(v, pv)
            pct = f", {pc:+.1f}%" if pc is not None else ""
            title = (f"{spec['short']}, week of {week}: ${v:.{nd}f} {spec['unit'].replace('dollars ', '')} "
                     f"({v - pv:+.{nd}f}{pct})")
            summary = (f"The {spec['name']} was ${v:.{nd}f} {spec['unit'].replace('dollars ', '')} for the week of {week}, "
                       f"versus ${pv:.{nd}f} the week before ({v - pv:+.{nd}f}{pct}). "
                       "Source: U.S. Energy Information Administration.")
        out.append(_entry(f"eia:{spec['series']}:{dt}", title, f"{spec['link']}?period={dt}", summary))
    return out


# ------------------------------------------------------------------ Yale Budget Lab: listing page (no feed)
class _TeaserParser(HTMLParser):
    """Reads the Budget Lab's "Our Work" listing with the standard library parser. A teaser is a link to
    /research/<name> that contains elements with the classes view__publication-teaser-title, -publish-date
    (holding a <time datetime=...>), -authors, -topics and -publication-type. Anything else is ignored."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.items, self.cur, self.depth, self.field, self.field_depth = [], None, 0, None, 0

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        cls = a.get("class") or ""
        if tag == "a" and self.cur is None and (a.get("href") or "").startswith("/research/"):
            self.cur = {"href": a["href"], "title": "", "date": "", "authors": "", "topic": "", "type": ""}
            self.depth = 1
            return
        if self.cur is None:
            return
        if tag == "a":
            self.depth += 1
        if tag == "time" and self.field == "date" and a.get("datetime") and not self.cur["date"]:
            self.cur["date"] = a["datetime"]
        for key, name in (("title", "view__publication-teaser-title"), ("authors", "view__publication-teaser-authors"),
                          ("topic", "view__publication-teaser-topics"), ("type", "view__publication-teaser-publication-type"),
                          ("date", "view__publication-teaser-publish-date")):
            if name in cls.split():
                self.field = key
                self.field_depth = 0
                return
        if self.field:
            self.field_depth += 1 if tag == "div" else 0

    def handle_endtag(self, tag):
        if self.cur is None:
            return
        if tag == "a":
            self.depth -= 1
            if self.depth <= 0:
                self.items.append(self.cur)
                self.cur, self.field = None, None
            return
        if tag == "div" and self.field:
            if self.field_depth > 0:
                self.field_depth -= 1
            else:
                self.field = None

    def handle_data(self, data):
        if self.cur is not None and self.field in ("title", "authors", "topic", "type"):
            self.cur[self.field] = (self.cur[self.field] + " " + data).strip()


def parse_budget_lab(page_html, base="https://budgetlab.yale.edu/"):
    p = _TeaserParser()
    p.feed(page_html)
    out = []
    for it in p.items:
        title = re.sub(r"\s+", " ", it["title"]).strip()
        if not title or not it["href"]:
            continue
        out.append({"title": title, "url": urljoin(base, it["href"].split("#")[0].split("?")[0]),
                    "date": (it["date"] or "")[:10], "authors": re.sub(r"\s+", " ", it["authors"]).strip(),
                    "topic": re.sub(r"\s+", " ", it["topic"]).strip(), "type": re.sub(r"\s+", " ", it["type"]).strip()})
    return out


def budget_lab(source):
    r = _get("https://budgetlab.yale.edu/our-work", headers=headers_for("https://budgetlab.yale.edu/"),
             max_bytes=6 * 1024 * 1024)
    items = parse_budget_lab(r.text)
    if not items:
        # a 200 page with no recognisable publications: the layout changed. Fail loudly so it shows in Source health.
        raise ApiError("Yale Budget Lab: no publications found on the page (the site layout may have changed)")
    out, seen = [], set()
    for it in items:
        if it["url"] in seen:
            continue
        seen.add(it["url"])
        bits = [f"{it['type']}." if it["type"] else "", f"Topic: {it['topic']}." if it["topic"] else "",
                f"By {it['authors']}." if it["authors"] else ""]
        summary = (" ".join(b for b in bits if b) + " Published by The Budget Lab at Yale.").strip()
        out.append({"guid": it["url"], "title": it["title"], "link": it["url"],
                    "published": _date_iso(it["date"], 12) if re.fullmatch(r"\d{4}-\d{2}-\d{2}", it["date"]) else None,
                    "summary": summary})
    return out


# ------------------------------------------------------------------ Harvard Joint Center for Housing Studies (listing page, no feed)
class _JchsCardParser(HTMLParser):
    """Reads the "latest research" cards on jchs.harvard.edu/research. A card is
    <article class="m-card" data-style="crop"> holding <a class="m-card__link" href=...>, an
    <h3 class="m-card__title"> and a <time datetime=...>, plus a category (Blog, Working Papers, ...).
    Cards without a date (research-area links, signature reports) are ignored by the caller."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.cards, self.cur, self.depth, self.in_title, self.in_cat = [], None, 0, False, False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        cls = (a.get("class") or "").split()
        if tag == "article" and self.cur is None and "m-card" in cls and a.get("data-style") == "crop":
            self.cur = {"href": "", "title": "", "hidden": "", "date": "", "category": ""}
            self.depth = 1
            return
        if self.cur is None:
            return
        if tag == "article":
            self.depth += 1                      # the image wraps an empty <article>
        if tag == "a" and "m-card__link" in cls and a.get("href") and not self.cur["href"]:
            self.cur["href"] = a["href"]
        if tag in ("h1", "h2", "h3") and "m-card__title" in cls:
            self.in_title = True
        if tag == "span" and "visually-hidden" in cls:
            self.cur["_hidden"] = True
        if tag == "time" and a.get("datetime") and not self.cur["date"]:
            self.cur["date"] = a["datetime"]
        if "a-date__category" in cls:
            self.in_cat = True

    def handle_startendtag(self, tag, attrs):
        pass

    def handle_endtag(self, tag):
        if self.cur is None:
            return
        if tag in ("h1", "h2", "h3"):
            self.in_title = False
        if tag == "span":
            self.cur.pop("_hidden", None)
        if tag == "div":
            self.in_cat = False
        if tag == "article":
            self.depth -= 1
            if self.depth <= 0:
                self.cur.pop("_hidden", None)
                self.cards.append(self.cur)
                self.cur, self.in_title, self.in_cat = None, False, False

    def handle_data(self, data):
        if self.cur is None:
            return
        if self.in_title:
            self.cur["title"] += data
        elif self.cur.get("_hidden"):
            self.cur["hidden"] += data
        elif self.in_cat:
            self.cur["category"] += data


def parse_jchs(page_html, base="https://www.jchs.harvard.edu/"):
    p = _JchsCardParser()
    p.feed(page_html)
    out = []
    for c in p.cards:
        title = re.sub(r"\s+", " ", c["title"] or c["hidden"]).strip()
        date = (c["date"] or "")[:10]
        if not title or not c["href"] or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
            continue
        out.append({"title": title, "url": urljoin(base, c["href"].split("#")[0].split("?")[0]), "date": date,
                    "category": re.sub(r"\s+", " ", c["category"]).strip()})
    return out


def jchs(source):
    url = "https://www.jchs.harvard.edu/research"
    r = _get(url, headers=headers_for(url), max_bytes=6 * 1024 * 1024)
    items = parse_jchs(r.text)
    if not items:
        raise ApiError("Harvard JCHS: no dated research cards found on the page (the site layout may have changed)")
    out, seen = [], set()
    for it in items:
        if it["url"] in seen:
            continue
        seen.add(it["url"])
        kind = f"{it['category']}. " if it["category"] else ""
        out.append({"guid": it["url"], "title": it["title"], "link": it["url"], "published": _date_iso(it["date"], 12),
                    "summary": f"{kind}Published by the Harvard Joint Center for Housing Studies."})
    return out


# ------------------------------------------------------------------ NBER fallback: RePEc/IDEAS listing of NBER working papers
NBER_FALLBACK_URL = "https://ideas.repec.org/s/nbr/nberwo.html"
_REPEC_NBER = re.compile(r'<B>\s*(\d{3,6})\s*<A\s+HREF="/p/nbr/nberwo/\d+\.html"\s*>(.*?)</A>\s*</B>'
                         r'(?:\s*<BR>\s*<I>by</I>\s*([^<\n]*))?', re.I | re.S)


def parse_repec_nber(page_html):
    """Newest first, as listed on the IDEAS series page (papers are listed by descending NBER number)."""
    out, seen = [], set()
    for num, title, authors in _REPEC_NBER.findall(page_html or ""):
        if num in seen:
            continue
        seen.add(num)
        title = re.sub(r"\s+", " ", _html.unescape(title)).strip()
        if title:
            out.append({"number": num, "title": title, "authors": re.sub(r"\s+", " ", _html.unescape(authors or "")).strip()})
    out.sort(key=lambda x: int(x["number"]), reverse=True)
    return out


NBER_SEEN_FILE = "nber_seen.json"
_NBER_NUM = re.compile(r"(?:/papers/w|/p/nbr/nberwo/|[?&]q=w|nber\.org/[^\s]*?/w)(\d{3,6})\b", re.I)


def nber_number(*urls):
    """The NBER working paper number ('36085') from a link, guid or id, or None."""
    for u in urls:
        m = _NBER_NUM.search(str(u or ""))
        if m:
            return m.group(1)
        m = re.search(r"\bw(\d{4,6})\b", str(u or ""), re.I)
        if m:
            return m.group(1)
    return None


def _nber_seen_path():
    import config
    return Path(config.DATA_DIR) / NBER_SEEN_FILE


def nber_seen_load():
    try:
        return set(str(x) for x in json.loads(_nber_seen_path().read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return set()


def nber_seen_add(numbers):
    numbers = {str(n) for n in numbers if n}
    if not numbers:
        return
    seen = nber_seen_load() | numbers
    keep = sorted(seen, key=lambda x: int(x) if x.isdigit() else 0, reverse=True)[:1000]
    try:
        path = _nber_seen_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(keep), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass


def nber_repec(source):
    """Stand-in for the NBER feed while nber.org is down. The listing has no dates, so papers are returned
    undated (the app dates them with the time they were first seen). Papers whose number is already in the
    shared seen file (written when a scan stores an NBER paper from either path) are left out. On the very
    first fallback run only the newest NBER_REPEC_NEWEST papers are considered."""
    r = _get(NBER_FALLBACK_URL, headers={"User-Agent": user_agent()}, max_bytes=4 * 1024 * 1024)
    papers = parse_repec_nber(r.text)
    if not papers:
        raise ApiError("NBER fallback: no NBER working papers found on the RePEc/IDEAS listing (layout may have changed)")
    seen = nber_seen_load()
    pool = papers[:NBER_REPEC_NEWEST]          # newest first; older papers are never backfilled
    out = []
    for p in pool:
        if p["number"] in seen:
            continue
        link = f"https://www.nber.org/papers/w{p['number']}"
        by = f" By {p['authors']}." if p["authors"] else ""
        out.append({"guid": link, "title": p["title"], "link": link, "published": None, "nber_number": p["number"],
                    "summary": f"NBER Working Paper {p['number']}.{by} Listed on RePEc/IDEAS "
                               f"(ideas.repec.org/p/nbr/nberwo/{p['number']}.html) while nber.org is unavailable."})
    return out


NBER_REPEC_NEWEST = 15


HANDLERS = {
    "sec_8k": sec_8k,
    "treasury_auctions": treasury_auctions,
    "treasury_debt": treasury_debt,
    "treasury_rates": treasury_rates,
    "bls": bls,
    "fred": fred,
    "eia": eia,
    "budget_lab": budget_lab,
    "jchs": jchs,
    "nber_repec": nber_repec,
}


def fetch(source):
    """Entries for one data source (same shape as a feed's). Raises SourceSkipped or ApiError."""
    h = HANDLERS.get(source.get("kind"))
    if h is None:
        raise ApiError(f"unknown source kind: {source.get('kind')}")
    try:
        return h(source)
    except (ApiError, SourceSkipped):
        raise
    except Exception as e:                      # a bug or a surprise in the data: report it, never crash the scan
        raise ApiError(redact(f"{e.__class__.__name__}: {e}")[:300])
