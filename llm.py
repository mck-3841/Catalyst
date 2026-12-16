"""Talks to the AI model (any OpenAI-compatible API: OpenAI, xAI, etc.).
In demo mode it returns clearly-labelled placeholder text instead."""
import json
import re

import budget
import config
import sectors as SECT
import tickers as TICK

DEMO_TAG = "[DEMO, NO API KEY]"

ANALYSIS_PROMPT = """You are a careful, nonpartisan financial and economic analyst.
Read the {kind} below and assess its likely impact. Be specific and factual; if the
impact is small or uncertain, say so plainly rather than exaggerating.

Return ONLY a JSON object with exactly these keys:
{{
  "summary": "one sentence summary of the {kind}",
  "key_finding": "{key_finding_hint}",
  "industries": "2-4 sentences: which other industries/sectors are affected and how",
  "global_economy": "1-3 sentences: impact on the global economy (growth, inflation, trade, rates)",
  "market_sectors": "stock market sectors, indices or asset classes most exposed (e.g. 'S&P 500 Energy, Brent crude, US 10-yr Treasuries')",
  "market_direction": "one of: positive, negative, mixed, neutral",
  "market_magnitude": "one of: negligible, small, moderate, large",
  "market_horizon": "one of: days, weeks, months, years",
  "market_notes": "1-2 sentences explaining the likely stock market impact",
  "sectors": ["0-3 most affected sectors, chosen ONLY from: {sector_list}"],
  "tickers": {tickers_hint},
  "impact_score": 1
}}
impact_score is an integer 1-5: 1 = negligible, 2 = minor, 3 = notable, 4 = major, 5 = market-moving.

Source: {source}  |  Category: {category}  |  Published: {published}
Title: {title}
Text ({content_source}):
{content}
"""

BATCH_PROMPT = """You are a careful, nonpartisan financial and economic analyst.
Below are {n} separate items (news articles or research publications). Assess EACH one
independently for its likely impact. Be specific and factual; if the impact is small or
uncertain, say so plainly rather than exaggerating.

Return ONLY a JSON object of the form {{"results": [ ... ]}} with exactly one entry per item,
each entry having exactly these keys:
{{
  "id": the item's id number exactly as given,
  "summary": "one sentence summary",
  "key_finding": "research: the single most important finding (1-2 sentences); news: the single most important fact (1 sentence)",
  "industries": "2-4 sentences: which other industries/sectors are affected and how",
  "global_economy": "1-3 sentences: impact on the global economy (growth, inflation, trade, rates)",
  "market_sectors": "stock market sectors, indices or asset classes most exposed",
  "market_direction": "one of: positive, negative, mixed, neutral",
  "market_magnitude": "one of: negligible, small, moderate, large",
  "market_horizon": "one of: days, weeks, months, years",
  "market_notes": "1-2 sentences explaining the likely stock market impact",
  "sectors": ["0-3 most affected sectors, chosen ONLY from: {sector_list}"],
  "tickers": {tickers_hint},
  "impact_score": integer 1-5 (1 = negligible, 2 = minor, 3 = notable, 4 = major, 5 = market-moving)
}}

{items}
"""

TICKERS_HINT = ('["Yahoo Finance symbols of the stocks, ETFs or commodities this item is directly about or '
                'names, at most 4, e.g. NVDA, XOM, GLD, CL=F (crude oil), BZ=F (Brent), GC=F (gold), '
                'NG=F (natural gas), HG=F (copper), ZW=F (wheat). Use [] if none. Only real symbols; '
                'never invent one"]')

BATCH_ITEM = """=== ITEM id={id} ({kind}) ===
Source: {source}  |  Category: {category}  |  Published: {published}
Title: {title}
Text ({content_source}):
{content}
"""

BRIEFING_PROMPT = """You are writing a short evening market briefing for one private investor.
Below are today's analysed stories (each already has an impact assessment). Pick the {n} that
matter MOST for markets (prefer high impact scores, broad market effects, and stories confirmed
by several sources; avoid picking two items about the same event).

Return ONLY a JSON object:
{{
  "overview": "2-3 sentences: the day's overall market picture",
  "top": [
    {{"id": the story's id number exactly as given,
      "headline": "short headline in your own words",
      "why_it_matters": "2-3 sentences: why it moves markets",
      "sectors": "sectors / assets most exposed",
      "direction": "one of: positive, negative, mixed, neutral"}}
  ],
  "watch_next": "1-2 sentences: what to watch for tomorrow"
}}

STORIES:
{stories}
"""

CHANGE_PROMPT = """You track how news stories and research findings evolve over time.
Below is what was previously reported on a topic, followed by a newer item on the same topic.
Decide whether the newer item CHANGES the facts or conclusions (new numbers, a reversal,
a correction, a major new development) or merely repeats/re-words them.

PREVIOUS ({prev_source}, {prev_published}):
Title: {prev_title}
Summary: {prev_summary}
Previous impact assessment: score {prev_score}/5, market {prev_direction}

NEWER ({new_source}, {new_published}):
Title: {new_title}
Summary / text: {new_text}
New impact assessment: score {new_score}/5, market {new_direction}

Return ONLY a JSON object:
{{
  "changed": true or false,
  "headline": "short label for the story, max 10 words",
  "what_changed": "1-2 sentences describing what is new or different",
  "old_claim": "the key earlier claim/fact (one sentence)",
  "new_claim": "the key new claim/fact (one sentence)",
  "impact_changed": true or false,
  "impact_note": "one sentence on whether/how the economic or market impact assessment changed"
}}
"""

EDIT_PROMPT = """An article was edited after it was first published. Compare the two versions.

OLD VERSION
Title: {old_title}
Text: {old_text}

NEW VERSION
Title: {new_title}
Text: {new_text}

Return ONLY a JSON object:
{{
  "changed": true if facts, numbers or conclusions changed (false for typo/formatting-only edits),
  "headline": "short label for the story, max 10 words",
  "what_changed": "1-2 sentences describing the edit",
  "old_claim": "the key claim/fact before the edit",
  "new_claim": "the key claim/fact after the edit",
  "impact_changed": true or false,
  "impact_note": "one sentence on whether the economic/market significance changed"
}}
"""


class LLM:
    def __init__(self, demo=False):
        self.demo = demo or not config.has_api_key()
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.calls = 0
        self.cost = 0.0
        self.client = None
        if not self.demo:
            from openai import OpenAI
            # no automatic retries: a retried call is a second charge the cap check didn't see
            self.client = OpenAI(api_key=config.API_KEY, base_url=config.BASE_URL, max_retries=0, timeout=180)

    # ---------- low level ----------
    def _chat_json(self, prompt):
        system = "You reply with a single valid JSON object and nothing else."
        # stops here when the cap is reached, or when this call's worst case could pass it
        budget.guard(budget.estimate(len(prompt) + len(system), config.MAX_OUTPUT_TOKENS))
        resp = self.client.chat.completions.create(
            model=config.MODEL,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ],
            temperature=0.2,
            max_tokens=config.MAX_OUTPUT_TOKENS,     # hard ceiling on one reply's output (incl. reasoning)
        )
        if getattr(resp, "usage", None):
            self.prompt_tokens += resp.usage.prompt_tokens or 0
            self.completion_tokens += resp.usage.completion_tokens or 0
            self.cost += budget.record(resp.usage, config.MODEL, "chat")
        return parse_json(resp.choices[0].message.content or "")

    def embed(self, texts):
        """Return a list of embedding vectors, or None if embeddings aren't configured."""
        if self.demo or not config.EMBED_MODEL:
            return None
        try:
            budget.guard(budget.estimate(sum(len(t[:8000]) for t in texts), 0))
            resp = self.client.embeddings.create(model=config.EMBED_MODEL, input=[t[:8000] for t in texts])
            if getattr(resp, "usage", None):
                self.prompt_tokens += resp.usage.prompt_tokens or 0
                self.cost += budget.record(resp.usage, config.EMBED_MODEL, "embed")
            return [d.embedding for d in resp.data]
        except Exception as e:  # provider may not support embeddings
            print(f"  (embeddings unavailable, using word similarity instead: {e})")
            return None

    # ---------- high level ----------
    def analyze(self, item):
        research = item["type"] == "research"
        if self.demo:
            return demo_analysis(item)
        prompt = ANALYSIS_PROMPT.format(
            kind="research publication" if research else "news article", tickers_hint=TICKERS_HINT,
            key_finding_hint=("1-2 sentences: the single most important finding of this research"
                              if research else "1 sentence: the single most important fact in the article"),
            source=item["source"], category=item["category"], published=item["published"] or "unknown",
            title=item["title"], content_source=item["content_source"] or "feed summary",
            content=(item["content"] or item["feed_summary"] or "")[: config.MAX_ARTICLE_CHARS],
            sector_list=", ".join(SECT.NAMES),
        )
        self.calls += 1
        return clean_analysis(self._chat_json(prompt))

    def analyze_batch(self, items, log=print):
        """Analyse several items in ONE AI call. Returns {item_id: analysis}. Any item missing
        from (or broken in) the reply is retried on its own, so one bad reply never loses work."""
        if self.demo:
            return {it["id"]: demo_analysis(it) for it in items}
        if len(items) == 1:
            return {items[0]["id"]: self.analyze(items[0])}
        blocks = []
        for it in items:
            blocks.append(BATCH_ITEM.format(
                id=it["id"], kind="research publication" if it["type"] == "research" else "news article",
                source=it["source"], category=it["category"], published=it["published"] or "unknown",
                title=it["title"], content_source=it["content_source"] or "feed summary",
                content=(it["content"] or it["feed_summary"] or "")[: config.MAX_ARTICLE_CHARS]))
        out = {}
        try:
            self.calls += 1
            data = self._chat_json(BATCH_PROMPT.format(n=len(items), tickers_hint=TICKERS_HINT, sector_list=", ".join(SECT.NAMES),
                                                       items="\n".join(blocks)))
            results = data.get("results") if isinstance(data, dict) else data
            wanted = {it["id"] for it in items}
            for r in results or []:
                if not isinstance(r, dict):
                    continue
                try:
                    rid = int(str(r.get("id")).strip())
                except (TypeError, ValueError):
                    continue
                if rid in wanted and r.get("summary") and rid not in out:
                    out[rid] = clean_analysis(r)
        except Exception as e:
            log(f"   ! batch reply unusable ({str(e)[:120]}); analysing these {len(items)} one by one")
        for it in items:                       # per-item fallback
            if it["id"] not in out:
                try:
                    out[it["id"]] = self.analyze(it)
                except Exception as e:
                    log(f"   ! analysis failed for '{it['title'][:50]}': {e}")
        return out

    def briefing(self, stories, n=5):
        """stories: list of dicts (id, title, sources, summary, impact_score, market_direction,
        market_sectors, market_notes). Returns dict with overview, top (list), watch_next."""
        if self.demo:
            return demo_briefing(stories, n)
        lines = []
        for st in stories:
            lines.append(f"[id={st['id']}] score {st.get('impact_score')}/5, market {st.get('market_direction')} | "
                         f"{st['title']} | sources: {st.get('sources')}\n  summary: {st.get('summary')}\n"
                         f"  sectors: {st.get('market_sectors')}\n  market notes: {st.get('market_notes')}")
        self.calls += 1
        data = self._chat_json(BRIEFING_PROMPT.format(n=n, stories="\n".join(lines)))
        if not isinstance(data, dict) or not isinstance(data.get("top"), list):
            raise ValueError("briefing reply had no 'top' list")
        data["top"] = [{k: _text(v) if k != "id" else v for k, v in t.items()}
                       for t in data["top"] if isinstance(t, dict)]
        for k in ("overview", "watch_next"):
            data[k] = _text(data.get(k))
        return data

    def compare(self, prev, new):
        """prev/new: dicts with item + analysis fields. Returns change dict."""
        if self.demo:
            return demo_change(prev, new, kind="follow-up")
        self.calls += 1
        return clean_change(self._chat_json(CHANGE_PROMPT.format(
            prev_source=prev["source"], prev_published=prev["published"], prev_title=prev["title"],
            prev_summary=prev.get("summary") or prev.get("feed_summary") or "",
            prev_score=prev.get("impact_score"), prev_direction=prev.get("market_direction"),
            new_source=new["source"], new_published=new["published"], new_title=new["title"],
            new_text=(new.get("summary") or "") + "\n" + (new.get("content") or "")[:3000],
            new_score=new.get("impact_score"), new_direction=new.get("market_direction"),
        )))

    def compare_edit(self, old_title, old_text, new_title, new_text):
        if self.demo:
            return demo_change({"title": old_title}, {"title": new_title}, kind="article edited")
        self.calls += 1
        return clean_change(self._chat_json(EDIT_PROMPT.format(
            old_title=old_title, old_text=(old_text or "")[:3000],
            new_title=new_title, new_text=(new_text or "")[:3000])))


def parse_json(text):
    """Read the AI's JSON reply, tolerating ```code fences```, text around the JSON,
    and trailing commas."""
    text = (text or "").strip()
    text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.M).strip()
    for candidate in _candidates(text):
        for attempt in (candidate, re.sub(r",\s*([}\]])", r"\1", candidate)):
            try:
                return json.loads(attempt)
            except json.JSONDecodeError:
                continue
    raise ValueError(f"reply was not valid JSON: {text[:150]!r}")


def _candidates(text):
    yield text
    for open_c, close_c in (("{", "}"), ("[", "]")):
        i, j = text.find(open_c), text.rfind(close_c)
        if i != -1 and j > i:
            yield text[i:j + 1]


VALID = {"market_direction": ("positive", "negative", "mixed", "neutral"),
         "market_magnitude": ("negligible", "small", "moderate", "large"),
         "market_horizon": ("days", "weeks", "months", "years")}


def clean_analysis(data):
    """Make one analysis safe to store: right types, score 1-5, sector names from the list."""
    if not isinstance(data, dict):
        raise ValueError("analysis was not a JSON object")
    out = {}
    for k in ("summary", "key_finding", "industries", "global_economy", "market_sectors", "market_notes"):
        v = data.get(k, "")
        out[k] = v if isinstance(v, str) else json.dumps(v) if v else ""
    for k, ok in VALID.items():
        v = str(data.get(k, "") or "").strip().lower()
        out[k] = v if v in ok else (v or "")
    try:
        out["impact_score"] = max(1, min(5, int(data.get("impact_score", 1))))
    except (TypeError, ValueError, OverflowError):        # OverflowError: the AI wrote Infinity
        out["impact_score"] = 1
    tags = data.get("sectors") or []
    if isinstance(tags, str):
        tags = [t for t in re.split(r"[,;]", tags)]
    out["sector_tags"] = json.dumps(SECT.normalise(tags))
    out["tickers"] = json.dumps(TICK.normalise(data.get("tickers") or data.get("symbols")))
    return out


def _text(v):
    """Any JSON value as display text ('' for nothing)."""
    if v is None:
        return ""
    return v if isinstance(v, str) else json.dumps(v)


def _flag(v):
    """A yes/no from the AI. Only a real true (or the words true/yes/1) counts; "false" as text is false."""
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return v == 1
    return str(v or "").strip().lower() in ("true", "yes", "1")


def clean_change(data):
    """Make a 'what changed' reply safe to store: real yes/no flags, plain text fields."""
    if not isinstance(data, dict):
        raise ValueError("change check reply was not a JSON object")
    out = {k: _text(data.get(k))[:1000] for k in ("headline", "what_changed", "old_claim", "new_claim", "impact_note")}
    out["changed"] = _flag(data.get("changed"))
    out["impact_changed"] = _flag(data.get("impact_changed"))
    return out


# ---------------- demo placeholders ----------------
def demo_analysis(item):
    research = item["type"] == "research"
    score = (len(item["title"]) % 5) + 1  # arbitrary, just so filters have something to filter
    return {
        "summary": f"{DEMO_TAG} Placeholder summary for: {item['title']}",
        "key_finding": f"{DEMO_TAG} Placeholder key finding" + (" of this research." if research else "."),
        "industries": f"{DEMO_TAG} With an API key, this explains which other industries and sectors this affects.",
        "global_economy": f"{DEMO_TAG} With an API key, this explains the effect on global growth, inflation, trade and rates.",
        "market_sectors": f"{DEMO_TAG} e.g. sectors/indices exposed",
        "market_direction": ["positive", "negative", "mixed", "neutral"][score % 4],
        "market_magnitude": ["negligible", "small", "moderate", "large"][score % 4],
        "market_horizon": ["days", "weeks", "months", "years"][score % 4],
        "market_notes": f"{DEMO_TAG} With an API key, this explains the likely stock market impact.",
        "impact_score": score,
        "sector_tags": json.dumps(SECT.guess(f"{item['title']} {(item.get('content') or '')[:1500]}")[:3]),
    }


def demo_briefing(stories, n):
    top = sorted(stories, key=lambda s: (-(s.get("impact_score") or 0), s["id"]))[:n]
    return {
        "overview": f"{DEMO_TAG} Placeholder overview. With an API key the AI summarises the day's market picture.",
        "top": [{"id": s["id"], "headline": s["title"],
                 "why_it_matters": f"{DEMO_TAG} Placeholder: with an API key this explains why it moves markets.",
                 "sectors": s.get("market_sectors") or "", "direction": s.get("market_direction") or "neutral"}
                for s in top],
        "watch_next": f"{DEMO_TAG} Placeholder: what to watch tomorrow.",
    }


def demo_change(prev, new, kind):
    return {
        "changed": True,
        "headline": f"{DEMO_TAG} " + (new.get("title") or "")[:60],
        "what_changed": f"{DEMO_TAG} Placeholder: with an API key the AI describes what is new or different ({kind}).",
        "old_claim": prev.get("title", ""),
        "new_claim": new.get("title", ""),
        "impact_changed": False,
        "impact_note": f"{DEMO_TAG} Placeholder impact note.",
    }
