"""Groups articles about the same topic into 'stories' and spots when a story changes.

How matching works:
  * If EMBED_MODEL is set in .env, it uses AI embeddings (meaning-based similarity).
  * Otherwise it uses TF-IDF word similarity (free, built in, no AI needed).
A new item is attached to the most similar earlier item from the last STORY_WINDOW_DAYS
days if the similarity is above the threshold; the AI then decides whether the new item
changes the facts or conclusions, and if so a 'What changed' update is recorded.
"""
import json
import math
import re
from collections import Counter
from datetime import datetime, timedelta, timezone

import config
from db import now_iso

STORY_WINDOW_DAYS = 14
EMBED_THRESHOLD = 0.55      # used only with embeddings
MAX_CHANGE_CHECKS = 12      # most "what changed" AI calls per scan (cost control)
SAME_SOURCE_PENALTY = 0.15  # a publisher's own items share wording, so require more overlap

STOP = set("""a an and are as at be been but by for from has have he her his i in into is it its
of on or our over said says she that the their them they this to up was we were what when which
who will with would you not new after more than about how why can could may also us u.s just
one two first last year years week day today amid out off—""".split())


def tokens(text):
    words = re.findall(r"[a-z0-9][a-z0-9'\-]+", (text or "").lower())
    return [w for w in words if w not in STOP and len(w) > 2]


def tfidf_vectors(docs):
    toks = [Counter(tokens(d)) for d in docs]
    df = Counter()
    for t in toks:
        df.update(t.keys())
    n = len(docs)
    vecs = []
    for t in toks:
        v = {w: (1 + math.log(c)) * math.log((n + 1) / (df[w] + 0.5)) for w, c in t.items()}
        norm = math.sqrt(sum(x * x for x in v.values())) or 1.0
        vecs.append({w: x / norm for w, x in v.items()})
    return vecs


def cos_sparse(a, b):
    if len(a) > len(b):
        a, b = b, a
    return sum(x * b.get(w, 0.0) for w, x in a.items())


def cos_dense(a, b):
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a)) or 1.0
    nb = math.sqrt(sum(y * y for y in b)) or 1.0
    return dot / (na * nb)


def _doc(row):
    # Title counts triple: headlines carry the topic most reliably.
    t = row["title"]
    return f"{t} {t} {t} {(row['feed_summary'] or '')[:300]}"


GENERIC = set("""january february march april may june july august september october november december
mon tue wed thu fri sat sun monday tuesday wednesday thursday friday saturday sunday committee report
reports document type date published board meeting update news press release statement new the this
quarterly annual review paper working note brief anonymous section""".split())


def entities(row):
    """Capitalised names (companies, people, places) in the headline/summary,
    ignoring words from the source's own name (e.g. 'Federal Reserve' in Fed releases)."""
    txt = row["title"] + " " + (row["feed_summary"] or "")[:300]
    own = set(tokens(row["source"]))
    found = {w.lower() for w in re.findall(r"\b[A-Z][A-Za-z0-9\-]{2,}", txt)}
    return {w for w in found if w not in STOP and w not in GENERIC and w not in own}


def source_noise(rows):
    """Words that appear in most items from the same source (feed boilerplate such as
    'appeared first on pv magazine' or the source's own name/acronym) carry no topic signal."""
    by_src = {}
    for r in rows:
        by_src.setdefault(r["source"], []).append(set(tokens(_doc(r))))
    noise = {}
    for src, docs in by_src.items():
        words = set(tokens(src))
        words |= {"".join(w[0] for w in re.findall(r"[A-Za-z]+", src.split("(")[0]) if w[0].isupper()).lower()}
        if len(docs) >= 4:
            cnt = Counter(w for d in docs for w in d)
            words |= {w for w, c in cnt.items() if c / len(docs) >= 0.6}
        noise[src] = words
    return noise


def clean_doc(row, noise):
    return " ".join(w for w in tokens(_doc(row)) if w not in noise.get(row["source"], ()))


def word_similarity(vec_a, vec_b, ent_a, ent_b):
    """TF-IDF cosine plus a bonus of 0.1 per shared name (max 3 names).
    The bonus only applies when the wording already overlaps a little (cosine >= 0.08)."""
    c = cos_sparse(vec_a, vec_b)
    return c + 0.1 * min(len(ent_a & ent_b), 3) if c >= 0.08 else c


def _full(con, item_id):
    return dict(con.execute(
        """SELECT i.*, a.summary, a.impact_score, a.market_direction FROM items i
           LEFT JOIN analyses a ON a.item_id=i.id WHERE i.id=?""", (item_id,)).fetchone())


def assign_stories(con, new_ids, llm, log=print):
    """Attach each new item to a story. Returns number of 'what changed' updates created."""
    if not new_ids:
        return 0
    since = (datetime.now(timezone.utc) - timedelta(days=STORY_WINDOW_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = [dict(r) for r in con.execute(
        "SELECT id, title, feed_summary, source, published, story_id, embedding FROM items "
        "WHERE published >= ? OR id IN (%s) ORDER BY published ASC" % ",".join("?" * len(new_ids)),
        (since, *new_ids)).fetchall()]
    idx = {r["id"]: i for i, r in enumerate(rows)}

    # Similarity vectors: embeddings if configured, else TF-IDF.
    use_embed = False
    if config.EMBED_MODEL and not llm.demo:
        missing = [r for r in rows if not r["embedding"]]
        if missing:
            embs = llm.embed([_doc(r) for r in missing])
            if embs:
                for r, e in zip(missing, embs):
                    r["embedding"] = json.dumps(e)
                    con.execute("UPDATE items SET embedding=? WHERE id=?", (r["embedding"], r["id"]))
                con.commit()
        use_embed = all(r["embedding"] for r in rows)
    if use_embed:
        vecs = [json.loads(r["embedding"]) for r in rows]
        sim, threshold = cos_dense, EMBED_THRESHOLD
    else:
        noise = source_noise(rows)
        tf = tfidf_vectors([clean_doc(r, noise) for r in rows])
        ents = [entities(r) - noise.get(r["source"], set()) for r in rows]
        vecs = list(zip(tf, ents))
        sim = lambda a, b: word_similarity(a[0], b[0], a[1], b[1])
        threshold = config.STORY_SIMILARITY

    updates, checks = 0, 0
    new_set = set(new_ids)
    for nid in sorted(new_ids, key=lambda i: rows[idx[i]]["published"] or ""):
        i = idx[nid]
        best, best_s = None, 0.0
        for j, other in enumerate(rows):
            if other["id"] == nid:
                continue
            # only compare with items that came earlier (older ones, or new ones already processed)
            if other["id"] in new_set and other["story_id"] is None:
                continue
            s = sim(vecs[i], vecs[j])
            if other["source"] == rows[i]["source"]:
                s -= SAME_SOURCE_PENALTY  # same publisher: demand stronger overlap
            if s > best_s:
                best, best_s = other, s
        if best is None or best_s < threshold:
            sid = con.execute("INSERT INTO stories (label, created_at, updated_at) VALUES (?,?,?)",
                              (rows[i]["title"][:120], now_iso(), now_iso())).lastrowid
            rows[i]["story_id"] = sid
            con.execute("UPDATE items SET story_id=? WHERE id=?", (sid, nid))
            continue

        sid = best["story_id"]
        if sid is None:
            sid = con.execute("INSERT INTO stories (label, created_at, updated_at) VALUES (?,?,?)",
                              (best["title"][:120], now_iso(), now_iso())).lastrowid
            best["story_id"] = sid
            con.execute("UPDATE items SET story_id=? WHERE id=?", (sid, best["id"]))
        rows[i]["story_id"] = sid
        con.execute("UPDATE items SET story_id=? WHERE id=?", (sid, nid))
        con.execute("UPDATE stories SET updated_at=? WHERE id=?", (now_iso(), sid))
        log(f"  story match ({best_s:.2f}): '{rows[i]['title'][:60]}'  ~  '{best['title'][:60]}'")

        if checks >= MAX_CHANGE_CHECKS:
            continue
        checks += 1
        # Save the story assignment first: the AI call records its cost on a separate database
        # connection, which would wait on this connection's open write and fail ("database is locked").
        con.commit()
        try:
            prev, new = _full(con, best["id"]), _full(con, nid)
            ch = llm.compare(prev, new)
        except Exception as e:
            log(f"  ! change check failed: {e}")
            continue
        if ch.get("changed"):
            try:
                record_update(con, sid, nid, best["id"], "follow-up", ch, llm.demo)
                updates += 1
            except Exception as e:                  # one bad reply must not stop the other stories
                log(f"  ! could not save a story update: {e}")
    con.commit()
    return updates


def record_update(con, story_id, item_id, prev_item_id, kind, ch, demo):
    con.execute(
        """INSERT INTO story_updates (story_id, item_id, prev_item_id, kind, headline, what_changed,
               old_claim, new_claim, impact_changed, impact_note, demo, created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (story_id, item_id, prev_item_id, kind, ch.get("headline", ""), ch.get("what_changed", ""),
         ch.get("old_claim", ""), ch.get("new_claim", ""), int(bool(ch.get("impact_changed"))),
         ch.get("impact_note", ""), int(demo), now_iso()))
