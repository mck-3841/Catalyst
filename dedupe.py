"""Finds REPEAT STORIES: the same event covered by different outlets within a short time.

Each group of repeats is a "cluster". The AI analyses only the first item (the "lead") of a
cluster; the other items reuse that analysis, and the dashboard shows one card listing every
source. Every item is still stored and archived on its own.

Matching is free (no AI): word similarity (TF-IDF) of the headline + start of the summary,
plus a bonus for shared names (companies, people, places). Settings in settings.yaml:
    dedupe.enabled, dedupe.window_hours (default 48), dedupe.similarity (default 0.45)
"""
from datetime import datetime, timedelta, timezone

import settings as S
from stories import clean_doc, entities, source_noise, tfidf_vectors, word_similarity


def _ts(s):
    try:
        return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _outlet(source):
    """'Bank of England (publications)' and 'Bank of England' are the same outlet."""
    return (source or "").split("(")[0].strip().lower()


def similarity_fn(rows):
    """Returns sim(i, j) for rows (dicts with title, feed_summary, source)."""
    noise = source_noise(rows)
    tf = tfidf_vectors([clean_doc(r, noise) for r in rows])
    ents = [entities(r) - noise.get(r["source"], set()) for r in rows]
    return lambda i, j: word_similarity(tf[i], tf[j], ents[i], ents[j])


def cluster_rows(rows, window_hours=None, threshold=None, fixed=None):
    """Pure function (no database): assign each row a cluster.
    rows: list of dicts with id, title, feed_summary, source, published (ISO).
    fixed: {row_index: cluster_key} for rows that already belong to a cluster (they are not moved).
    Rows are processed oldest first; each joins the cluster of its most similar EARLIER row from a
    DIFFERENT source published within window_hours, if similarity >= threshold.
    Returns (keys, scores): keys[i] = cluster key (the index of the cluster's lead row, or the
    fixed key), scores[i] = similarity to the row it matched (0 for leads)."""
    window = timedelta(hours=window_hours or S.get("dedupe.window_hours", 48))
    threshold = threshold if threshold is not None else S.get("dedupe.similarity", 0.45)
    fixed = fixed or {}
    sim = similarity_fn(rows)
    order = sorted(range(len(rows)), key=lambda i: (rows[i].get("published") or "", rows[i].get("id") or 0))
    keys, scores, done = [None] * len(rows), [0.0] * len(rows), []
    for i in order:
        if i in fixed:
            keys[i] = fixed[i]
            done.append(i)
            continue
        ti = _ts(rows[i].get("published"))
        best, best_s = None, 0.0
        for j in done:
            if _outlet(rows[j]["source"]) == _outlet(rows[i]["source"]):
                continue                      # same outlet = a follow-up, not a repeat
            tj = _ts(rows[j].get("published"))
            if ti and tj and abs(ti - tj) > window:
                continue
            s = sim(i, j)
            if s > best_s:
                best, best_s = j, s
        if best is not None and best_s >= threshold:
            keys[i], scores[i] = keys[best], best_s
        else:
            keys[i] = ("lead", i)
        done.append(i)
    return keys, scores


def assign_clusters(con, new_ids, log=print):
    """Put new items into repeat-story clusters (stored in items.dup_cluster = id of the lead item).
    Returns {item_id: lead_id} for new items that are repeats of an earlier item."""
    if not new_ids or not S.get("dedupe.enabled", True):
        for iid in new_ids:
            con.execute("UPDATE items SET dup_cluster=? WHERE id=? AND dup_cluster IS NULL", (iid, iid))
        con.commit()
        return {}
    hours = S.get("dedupe.window_hours", 48)
    since = (datetime.now(timezone.utc) - timedelta(hours=hours * 2 + 24)).strftime("%Y-%m-%dT%H:%M:%SZ")
    q = ",".join("?" * len(new_ids))
    rows = [dict(r) for r in con.execute(
        f"""SELECT id, title, feed_summary, source, published, dup_cluster FROM items
            WHERE (published >= ? AND dup_cluster IS NOT NULL) OR id IN ({q})""", (since, *new_ids))]
    new_set = set(new_ids)
    fixed = {i: r["dup_cluster"] for i, r in enumerate(rows) if r["id"] not in new_set and r["dup_cluster"]}
    keys, scores = cluster_rows(rows, fixed=fixed)
    repeats = {}
    for i, r in enumerate(rows):
        if r["id"] not in new_set:
            continue
        k = keys[i]
        lead = rows[k[1]]["id"] if isinstance(k, tuple) else k
        con.execute("UPDATE items SET dup_cluster=?, dup_score=? WHERE id=?", (lead, round(scores[i], 3), r["id"]))
        if lead != r["id"]:
            repeats[r["id"]] = lead
            lead_title = next((x["title"] for x in rows if x["id"] == lead), "")
            log(f"  repeat ({scores[i]:.2f}): {r['source']}: '{r['title'][:55]}'  =  '{lead_title[:55]}'")
    con.commit()
    return repeats
