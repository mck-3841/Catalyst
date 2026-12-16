"""Safe downloads for anything whose address comes from outside the app (feeds, article pages, the
Sources page's feed finder).

  * Only http:// and https:// addresses.
  * The host must be on the public internet: localhost, private networks (10.x, 172.16-31.x, 192.168.x,
    100.64.x carrier NAT, Fly's private fdaa:: network...), link-local and reserved addresses are refused.
  * Redirects are followed by hand (at most 5), and EVERY hop is checked the same way, so a public site
    can't bounce the server to an internal address.
  * Downloads stop at a size limit, so one huge or endless response can't use up the server's memory.
  * Every download also has a TOTAL time limit (deadline), so a site that drips a few bytes at a time can't
    hold a scan forever (the plain `timeout` only limits the wait between two pieces of data).
  * allowed_hosts (optional): every hop, redirects included, must stay on that list (used by data sources).

Remaining gap (small): the address is checked just before each request, and the request resolves the
name again, so a hostile DNS server could in theory answer differently the second time ("DNS
rebinding"). Only the admin can add sources, so this is accepted.
"""
import ipaddress
import socket
import time
from urllib.parse import urljoin, urlparse

import requests

MAX_REDIRECTS = 5
FEED_MAX_BYTES = 10 * 1024 * 1024        # 10 MB: far bigger than any real RSS/Atom feed
PAGE_MAX_BYTES = 5 * 1024 * 1024         # 5 MB of HTML per article page

DEFAULT_DEADLINE = 60                    # seconds for one whole download, redirects included
_NAT64 = [ipaddress.ip_network(n) for n in ("64:ff9b::/96", "64:ff9b:1::/48")]


class UnsafeURL(requests.RequestException):
    """The address (or a redirect) points somewhere the server must not fetch."""


class TooLarge(requests.RequestException):
    """The response was bigger than the size limit."""


def is_http_url(url):
    p = urlparse((url or "").strip())
    return p.scheme in ("http", "https") and bool(p.hostname)


def _ip_ok(ip):
    """Only addresses on the public internet (Python's is_global), after unwrapping IPv6 forms that carry an
    IPv4 address inside them (IPv4-mapped, 6to4, NAT64), which could otherwise reach a private IPv4 address."""
    if isinstance(ip, ipaddress.IPv6Address):
        inner = ip.ipv4_mapped or ip.sixtofour
        if inner is None and any(ip in n for n in _NAT64):
            inner = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        if inner is not None:
            return _ip_ok(inner)
    return ip.is_global and not ip.is_multicast


def is_public_http_url(url):
    """True for an http(s) address whose host resolves ONLY to public internet addresses."""
    if not is_http_url(url):
        return False
    p = urlparse(url.strip())
    try:
        port = p.port or (443 if p.scheme == "https" else 80)
    except ValueError:
        return False
    try:
        infos = socket.getaddrinfo(p.hostname, port, proto=socket.IPPROTO_TCP)
    except (OSError, UnicodeError):
        return False
    if not infos:
        return False
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0].split("%")[0])
        except ValueError:
            return False
        if not _ip_ok(ip):
            return False
    return True


class Response:
    """The parts of a requests.Response the app uses, with the body already read (size-limited)."""

    def __init__(self, r, content):
        self.status_code = r.status_code
        self.headers = r.headers
        self.url = r.url
        self.content = content
        self.encoding = r.encoding          # from the Content-Type header; utf-8 is assumed when missing

    @property
    def text(self):
        try:
            return self.content.decode(self.encoding or "utf-8", errors="replace")
        except LookupError:
            return self.content.decode("utf-8", errors="replace")

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code} for {self.url}")


class TooSlow(requests.RequestException):
    """The download took longer than its total time limit."""


def _check(url, allowed_hosts):
    if not is_public_http_url(url):
        raise UnsafeURL(f"refused to fetch a non-public or non-http address: {url[:200]}")
    if allowed_hosts is not None and (urlparse(url).hostname or "").lower() not in allowed_hosts:
        raise UnsafeURL(f"refused: {urlparse(url).hostname} is not on this source's host list")


def _read(r, max_bytes, deadline):
    buf, total = [], 0
    for chunk in r.iter_content(64 * 1024):
        total += len(chunk)
        if total > max_bytes:
            raise TooLarge(f"response is over the {max_bytes // 1024} KB limit")
        if time.monotonic() > deadline:
            raise TooSlow("the download took too long and was stopped")
        buf.append(chunk)
    return b"".join(buf)


def get(url, headers=None, timeout=25, max_bytes=PAGE_MAX_BYTES, deadline=DEFAULT_DEADLINE, allowed_hosts=None):
    """GET a public http(s) address safely. Raises UnsafeURL, TooLarge, TooSlow or a requests error."""
    cur = (url or "").strip()
    end = time.monotonic() + deadline
    timeout = (min(10, timeout), timeout)            # (connect, wait-between-data)
    for _ in range(MAX_REDIRECTS + 1):
        _check(cur, allowed_hosts)
        if time.monotonic() > end:
            raise TooSlow("the download took too long and was stopped")
        r = requests.get(cur, headers=headers, timeout=timeout, allow_redirects=False, stream=True)
        try:
            if r.is_redirect or r.status_code in (301, 302, 303, 307, 308):
                loc = r.headers.get("Location")
                if not loc:
                    return Response(r, b"")
                cur = urljoin(cur, loc)
                continue
            declared = r.headers.get("Content-Length")
            if declared and declared.isdigit() and int(declared) > max_bytes:
                raise TooLarge(f"response is {int(declared) // 1024} KB, over the {max_bytes // 1024} KB limit")
            return Response(r, _read(r, max_bytes, end))
        finally:
            r.close()
    raise UnsafeURL(f"too many redirects (more than {MAX_REDIRECTS})")


def post(url, json_body, headers=None, timeout=25, max_bytes=PAGE_MAX_BYTES, deadline=DEFAULT_DEADLINE,
         allowed_hosts=None):
    """POST a small JSON body to a public https address (used by the BLS data API, whose key goes in the
    body so it never appears in a URL). The address gets the same public-host check as get(); a redirect
    is NOT followed (a POST that is bounced somewhere else is treated as an error)."""
    cur = (url or "").strip()
    _check(cur, allowed_hosts)
    end = time.monotonic() + deadline
    r = requests.post(cur, json=json_body, headers=headers, timeout=(min(10, timeout), timeout),
                      allow_redirects=False, stream=True)
    try:
        if r.is_redirect or r.status_code in (301, 302, 303, 307, 308):
            raise UnsafeURL("the server answered with a redirect; not followed for POST requests")
        return Response(r, _read(r, max_bytes, end))
    finally:
        r.close()
