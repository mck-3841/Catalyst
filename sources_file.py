"""Add, switch on/off and remove sources in sources.yaml from the dashboard's Sources page (admin only).

The file is edited as TEXT, block by block, so the comments in it (the header explanation, the
"===== CATEGORY =====" dividers, the "NO WORKING FEED" notes and "removed at Bill's request")
and the order of the sources are kept exactly as they are.

Safe writing: a backup copy is saved first (the last 5 are kept in <data>/backups/), the new text is
written to a temporary file in the same folder and renamed over the old one (a scan never sees a
half-written file), and the result is checked with config's own loader before it replaces the old file.
An exclusive file lock (sources.yaml.lock) stops two edits from overlapping.
"""
import fcntl
import os
import re
import shutil
import tempfile
import time
from contextlib import contextmanager
from urllib.parse import urlparse

import yaml

import config

KEEP_BACKUPS = 5
FIELDS = ("name", "category", "type", "feed_url", "enabled", "paywalled")

START_RE = re.compile(r"^  - name\s*:")          # a source block starts here (two spaces before "-")
SECTION_RE = re.compile(r"^\s*#\s*=+.*=+\s*$")   # "  # ===== GENERAL NEWS ====="
COMMENT_RE = re.compile(r"^\s*#")
KEY_RE = re.compile(r"^(\s+)(?:-\s+)?([A-Za-z_][\w-]*)\s*:(.*)$")


class SourceError(Exception):
    """A change that was refused; the message is safe to show to the user."""


def sources_path():
    return config.SOURCES_FILE


def backup_dir():
    return config.DATA_DIR / "backups"


# ---------------------------------------------------------------- reading
def read_text(path=None):
    path = path or sources_path()
    with open(path, encoding="utf-8", newline="") as f:
        return f.read()


def _blocks(lines):
    """List of (start, end, entry_line) for every source block in the file.

    A block starts at its own comment lines right above "- name:" (e.g. "# NO WORKING FEED: ..."),
    and ends before the next block, before a category divider, or at the end of the file."""
    entries = [i for i, l in enumerate(lines) if START_RE.match(l)]
    starts = []
    for e in entries:
        s = e
        while s - 1 >= 0 and COMMENT_RE.match(lines[s - 1]) and not SECTION_RE.match(lines[s - 1]):
            s -= 1
        starts.append(s)
    out = []
    for n, e in enumerate(entries):
        s = starts[n]
        limit = starts[n + 1] if n + 1 < len(starts) else len(lines)
        end = e + 1
        while end < limit and not SECTION_RE.match(lines[end]) and not COMMENT_RE.match(lines[end]):
            # body lines: indented fields and blank lines; a comment line ends the body
            if lines[end].strip() and not lines[end].startswith("    "):
                break
            end += 1
        # trailing blank lines belong to the gap between blocks, not to the block
        while end - 1 > e and lines[end - 1].strip() == "":
            end -= 1
        out.append((s, end, e))
    return out


def _split_value_comment(rest):
    """' "General News"   # note' -> ('"General News"', '   # note')."""
    rest = rest.rstrip("\r\n")
    in_q = None
    for i, ch in enumerate(rest):
        if in_q:
            if ch == in_q:
                in_q = None
        elif ch in "\"'" and not rest[:i].strip():
            in_q = ch
        elif ch == "#" and i > 0 and rest[i - 1] in " \t":
            return rest[:i].rstrip(), rest[i - 1:]
    return rest.rstrip(), ""


def _fields(block_lines, entry_line_in_block):
    """{key: (line index in block, raw value, trailing comment)}"""
    out = {}
    for i in range(entry_line_in_block, len(block_lines)):
        m = KEY_RE.match(block_lines[i].rstrip("\r\n"))
        if m and (i == entry_line_in_block or m.group(1) == "    ") and not block_lines[i].lstrip().startswith("#"):
            val, com = _split_value_comment(m.group(3))
            out.setdefault(m.group(2), (i, val.strip(), com))
    return out


def _yaml_value(raw):
    if raw == "":
        return None
    try:
        return yaml.safe_load(raw)
    except yaml.YAMLError:
        return raw.strip("\"'")


def list_sources(path=None):
    """Every source block in the file, in file order (including ones without a feed address)."""
    text = read_text(path)
    lines = text.splitlines(keepends=True)
    out = []
    for n, (s, end, e) in enumerate(_blocks(lines)):
        f = _fields(lines[s:end], e - s)
        get = lambda k: _yaml_value(f[k][1]) if k in f else None
        name = get("name")
        if name is None:
            continue
        enabled_raw = get("enabled")
        enabled = True if enabled_raw is None else str(enabled_raw).strip().lower() not in ("false", "no", "0")
        t = str(get("type") or "news").strip().lower()
        out.append({
            "index": n,
            "name": str(name).strip(),
            "category": str(get("category") or "Uncategorized").strip(),
            "type": "research" if t.startswith("res") else "news",
            "feed_url": str(get("feed_url") or "").strip(),
            "enabled": enabled,
            "paywalled": str(get("paywalled") or "").strip().lower() in ("true", "yes", "1"),
            "kind": str(get("kind") or "").strip().lower(),
            "fields": sorted(f.keys()),
        })
    return out


def categories(path=None):
    seen = []
    for s in list_sources(path):
        if s["category"] not in seen:
            seen.append(s["category"])
    return sorted(seen, key=str.lower)


def norm_url(u):
    u = (u or "").strip()
    if not u:
        return ""
    p = urlparse(u)
    host = (p.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    port = f":{p.port}" if p.port and p.port not in (80, 443) else ""
    path = p.path.rstrip("/")
    q = ("?" + p.query) if p.query else ""
    return f"{host}{port}{path}{q}".lower()


def find_duplicate(name, feed_url, path=None):
    """Return (kind, source) if a source with this feed address or name exists, else None."""
    nu, nn = norm_url(feed_url), (name or "").strip().casefold()
    for s in list_sources(path):
        if nu and s["feed_url"] and norm_url(s["feed_url"]) == nu:
            return "feed", s
    for s in list_sources(path):
        if nn and s["name"].casefold() == nn:
            return "name", s
    return None


# ---------------------------------------------------------------- writing
@contextmanager
def _write_lock():
    path = sources_path()
    lock_path = path.with_name(path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+") as lf:
        deadline = time.time() + 10
        while True:
            try:
                fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.time() > deadline:
                    raise SourceError("Another change to the source list is still being saved. Try again in a moment.")
                time.sleep(0.2)
        try:
            yield
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)


def backups():
    d = backup_dir()
    if not d.exists():
        return []
    return sorted(d.glob("sources-*.yaml"), key=lambda p: (p.stat().st_mtime_ns, p.name), reverse=True)


def _save(new_text, expect_count_change=0, before_count=None):
    """Backup, validate, atomic replace. Returns the backup path."""
    path = sources_path()
    # validate the new text with the same loader the scans use
    try:
        data = yaml.safe_load(new_text)
    except yaml.YAMLError as e:
        raise SourceError(f"The change would break sources.yaml, so nothing was saved ({e.__class__.__name__}).")
    if not isinstance(data, dict) or not isinstance(data.get("sources"), list):
        raise SourceError("The change would break sources.yaml (no 'sources:' list), so nothing was saved.")
    bdir = backup_dir()
    bdir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    bak = bdir / f"sources-{stamp}.yaml"
    k = 1
    while bak.exists():
        bak = bdir / f"sources-{stamp}-{k}.yaml"
        k += 1
    shutil.copy2(path, bak)
    fd, tmp = tempfile.mkstemp(prefix=".sources-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(new_text)
            f.flush()
            os.fsync(f.fileno())
        shutil.copymode(path, tmp)
        # check the temp file loads through config's loader
        old = config.SOURCES_FILE
        try:
            config.SOURCES_FILE = type(old)(tmp)
            config.load_sources(include_disabled=True)
        finally:
            config.SOURCES_FILE = old
        os.replace(tmp, path)
    except SourceError:
        raise
    except Exception as e:
        raise SourceError(f"Could not save sources.yaml ({e}). The old file is unchanged.")
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    for old_bak in backups()[KEEP_BACKUPS:]:
        old_bak.unlink(missing_ok=True)
    return bak


def _nl(lines):
    for l in lines:
        if l.endswith("\r\n"):
            return "\r\n"
    return "\n"


def _scalar(v):
    """Format a text value for YAML, quoting when needed."""
    v = str(v).strip()
    plain_ok = bool(re.fullmatch(r"[A-Za-z][\w .,&'()/+\-]*", v)) and not v.endswith(" ")
    if plain_ok:
        try:
            if isinstance(yaml.safe_load(v), str) and ": " not in v and " #" not in v:
                return v
        except yaml.YAMLError:
            pass
    return '"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _block_text(name, category, typ, feed_url, enabled, paywalled, nl, extra=None):
    lines = [
        f"  - name: {_scalar(name)}",
        f"    category: {_scalar(category)}",
        f"    type: {'research' if str(typ).lower().startswith('res') else 'news'}",
        f"    feed_url: {feed_url.strip()}",
        f"    enabled: {'true' if enabled else 'false'}",
    ]
    if paywalled:
        lines.append("    paywalled: true")
    for k, v in (extra or {}).items():             # data-source settings, e.g. kind: bls
        lines.append(f"    {k}: {_scalar(v) if isinstance(v, str) else v}")
    return nl.join(lines) + nl


_CONTROL = re.compile(r"[\x00-\x1f\x7f\u0085\u2028\u2029]")


def _plain(value, what, limit=200):
    """One line of ordinary text. Line breaks and other control characters are refused, because the file is
    edited line by line and they could add lines of their own."""
    v = str(value or "").strip()
    if _CONTROL.search(v):
        raise SourceError(f"The {what} contains a line break or another control character. Nothing was saved.")
    if len(v) > limit:
        raise SourceError(f"The {what} is too long (at most {limit} characters). Nothing was saved.")
    return v


def _entry(index):
    """The list_sources() entry for block number `index` (None if there is none)."""
    return next((x for x in list_sources() if x["index"] == index), None)


def add_source(name, category, typ, feed_url, enabled=True, paywalled=False, extra=None, check_dns=True):
    """Add a new source. Placed at the end of the section for its category, else at the end of the file."""
    name, feed_url = _plain(name, "name"), _plain(feed_url, "feed address", 2000)
    category = _plain(category, "category") or "Uncategorized"
    if not name:
        raise SourceError("Give the source a name.")
    if not re.match(r"^https?://", feed_url, re.I):
        raise SourceError("The feed address must start with http:// or https://.")
    import netsafe
    if check_dns and not netsafe.is_public_http_url(feed_url):
        raise SourceError("That feed address isn't a public website (or can't be found), so it was not added.")
    if any(ch in feed_url for ch in "\r\n\t #"):
        raise SourceError("The feed address contains spaces or other characters that aren't allowed.")
    with _write_lock():
        dup = find_duplicate(name, feed_url)
        if dup:
            kind, s = dup
            state = "" if s["enabled"] else " (it is switched off; switch it on in the list below)"
            if kind == "feed":
                raise SourceError(f"That feed is already in the list as \"{s['name']}\"{state}. Nothing was added.")
            raise SourceError(f"A source named \"{s['name']}\" is already in the list{state}. "
                              "Pick a different name. Nothing was added.")
        text = read_text()
        lines = text.splitlines(keepends=True)
        nl = _nl(lines)
        new = _block_text(name, category, typ, feed_url, enabled, paywalled, nl, extra)
        blocks = _blocks(lines)
        same = []
        for b in blocks:
            s0, end0, e0 = b
            f = _fields(lines[s0:end0], e0 - s0)
            cat = _yaml_value(f["category"][1]) if "category" in f else "Uncategorized"
            if str(cat or "Uncategorized").strip().casefold() == category.casefold():
                same.append(b)
        if same:
            s, end, e = same[-1]
            # end of the last field line of that block (skip its trailing blank lines)
            pos = end
            while pos - 1 > e and lines[pos - 1].strip() == "":
                pos -= 1
            lines[pos:pos] = [nl, new]
        else:
            pos = len(lines)
            insert = []
            if lines and not lines[-1].endswith("\n"):
                insert.append(nl)
            if lines and lines[-1].strip():
                insert.append(nl)
            insert += [f"  # ===================== {category.upper()} ====================={nl}", nl, new]
            lines[pos:pos] = insert
        bak = _save("".join(lines))
    return bak


def set_enabled(index, enabled, expect_name=None):
    with _write_lock():
        text = read_text()
        lines = text.splitlines(keepends=True)
        nl = _nl(lines)
        blocks = _blocks(lines)
        if index >= len(blocks):
            raise SourceError("That source is no longer in the list. Reload the page.")
        s, end, e = blocks[index]
        f = _fields(lines[s:end], e - s)
        cur = _entry(index)
        if cur is None or (expect_name is not None and cur["name"] != expect_name):
            raise SourceError("The source list changed. Reload the page and try again.")
        if "enabled" in f:
            i, raw, com = f["enabled"]
            i += s
            indent = re.match(r"^(\s+)", lines[i]).group(1)
            gap = ""
            if com:
                # keep the spacing before a trailing comment (e.g. "   # removed at Bill's request")
                m = re.search(r"\S(\s+)#", lines[i].rstrip("\r\n"))
                gap = m.group(1) if m else " "
                com = com.lstrip()
            eol = "\r\n" if lines[i].endswith("\r\n") else ("\n" if lines[i].endswith("\n") else "")
            lines[i] = f"{indent}enabled: {'true' if enabled else 'false'}{gap}{com}{eol}"
        else:
            # add the line after the last field line of the block
            last = e
            for k, (i, raw, com) in f.items():
                last = max(last, s + i)
            indent = "    "
            lines.insert(last + 1, f"{indent}enabled: {'true' if enabled else 'false'}{nl}")
        _save("".join(lines))


def remove_source(index, expect_name=None):
    with _write_lock():
        text = read_text()
        lines = text.splitlines(keepends=True)
        blocks = _blocks(lines)
        if index >= len(blocks):
            raise SourceError("That source is no longer in the list. Reload the page.")
        s, end, e = blocks[index]
        cur = _entry(index)
        if cur is None or (expect_name is not None and cur["name"] != expect_name):
            raise SourceError("The source list changed. Reload the page and try again.")
        prev_blank = s > 0 and lines[s - 1].strip() == ""
        del lines[s:end]
        # if that leaves two blank lines (or a blank line at the end of the file), drop one
        if s > 0 and s - 1 < len(lines) and prev_blank and (s >= len(lines) or lines[s].strip() == ""):
            del lines[s - 1]
        _save("".join(lines))
    return cur


def set_fields(name, values, only_if_empty=None, clear_note=False, only_if=None):
    """Set or add fields on the source called `name` (e.g. {"feed_url": ..., "kind": ..., "enabled": True}),
    keeping the block's comments and layout. If only_if_empty is a field name (e.g. "feed_url"), nothing is
    changed unless that field is currently empty, so a source you have already set up yourself is left alone.
    clear_note=True also removes the block's old "NO WORKING FEED" comment.
    only_if is an optional {field: expected value}: nothing is changed unless every named field currently
    has exactly that value (an absent "enabled" counts as true), so a source you edited yourself is left alone.
    Returns True if the file was changed."""
    def render(k, v):
        if isinstance(v, bool):
            return "true" if v else "false"
        v = _plain(v, k, 2000) if isinstance(v, str) else v
        return str(v) if k == "feed_url" or not isinstance(v, str) else _scalar(v)

    with _write_lock():
        lines = read_text().splitlines(keepends=True)
        nl = _nl(lines)
        for s, end, e in _blocks(lines):
            f = _fields(lines[s:end], e - s)
            if "name" not in f or str(_yaml_value(f["name"][1])).strip().casefold() != name.strip().casefold():
                continue
            if only_if_empty and only_if_empty in f and _yaml_value(f[only_if_empty][1]):
                return False
            for k, want in (only_if or {}).items():
                have = _yaml_value(f[k][1]) if k in f else (True if k == "enabled" else "")
                if k == "enabled":
                    have = str(have).strip().lower() not in ("false", "no", "0", "off", "")
                    want = str(want).strip().lower() in ("true", "yes", "1", "on") if not isinstance(want, bool) else want
                elif str(have if have is not None else "").strip() != str(want if want is not None else "").strip():
                    return False
                if k == "enabled" and have != want:
                    return False
            if clear_note:        # drop a stale "# NO WORKING FEED: ..." note sitting above this block
                for n in range(s, e):
                    if re.match(r"^\s*#\s*NO WORKING FEED", lines[n]):
                        lines[n] = None
                lines = [l for l in lines if l is not None]
                for s, end, e in _blocks(lines):
                    f2 = _fields(lines[s:end], e - s)
                    if "name" in f2 and str(_yaml_value(f2["name"][1])).strip().casefold() == name.strip().casefold():
                        f = f2
                        break
                else:
                    return False                     # the block can't be found again: change nothing
            added = []
            for k, v in values.items():
                if k in f:
                    i = s + f[k][0]
                    indent = re.match(r"^(\s+)", lines[i]).group(1)
                    lines[i] = f"{indent}{k}: {render(k, v)}{nl}"      # a trailing comment on that line is dropped
                else:
                    added.append(f"    {k}: {render(k, v)}{nl}")
            lines[end:end] = added                                   # new fields go after the block's last field
            _save("".join(lines))
            return True
    return False


def has_source(name):
    return any(s["name"].casefold() == name.strip().casefold() for s in list_sources())
