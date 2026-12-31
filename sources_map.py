"""Read-only economic coverage map for the public/guest Sources tab (Concept 3).

Reads live enabled sources from config.load_sources(include_disabled=False), groups
categories into 7 economic pillars via a lightweight in-code mapping, and renders a
responsive desktop tree + iPhone vertical accordion via st.components.v2.
"""
from urllib.parse import urlparse

import config

PILLAR_ORDER = [
    "Industries, Consumers & Real Economy",
    "Markets & Banking",
    "Tech & AI Infrastructure",
    "Macro, Fiscal & Trade",
    "Energy & Commodities",
    "Central Banks",
    "Research & Think Tanks",
]

PILLAR_COLORS = {
    "Industries, Consumers & Real Economy": "#4f8a8b",
    "Markets & Banking": "#3d6fb6",
    "Tech & AI Infrastructure": "#2f9e8f",
    "Macro, Fiscal & Trade": "#b08a3e",
    "Energy & Commodities": "#8c6a3f",
    "Central Banks": "#5b7fa6",
    "Research & Think Tanks": "#7a6fa8",
    "Other": "#6b7280",
}

PILLAR_CATEGORIES = {
    "Central Banks": [
        "Central Banks",
    ],
    "Markets & Banking": [
        "U.S. Banking & Regulation",
        "Global Banking",
        "Financials",
        "Corporate Filings & Earnings",
    ],
    "Macro, Fiscal & Trade": [
        "Economic Data & Statistics",
        "Tax & Regulation",
        "Global Economic Policy & Trade",
    ],
    "Energy & Commodities": [
        "Energy",
        "Oil & Gas",
        "Utilities",
        "Renewables & the Power Grid",
        "Mining & Metals",
        "Materials",
    ],
    "Tech & AI Infrastructure": [
        "Tech Industry & Policy",
        "Information Technology",
        "Semiconductors",
        "Data Centers, Cloud & AI Infrastructure",
        "Telecom",
        "Communication Services",
        "Media",
    ],
    "Industries, Consumers & Real Economy": [
        "Health Care",
        "Biotech & Pharma",
        "Real Estate",
        "Consumer Discretionary",
        "Consumer Staples",
        "Retail",
        "Industrials",
        "Aerospace & Defense",
        "Transportation, Logistics & Shipping",
        "Supply Chains",
    ],
    "Research & Think Tanks": [
        "Research Centers & Think Tanks",
    ],
}

CATEGORY_TO_PILLAR = {
    cat: pillar
    for pillar, cats in PILLAR_CATEGORIES.items()
    for cat in cats
}

# Human-readable site homepages for API/feed hosts that don't serve a friendly page at root.
_SITE_OVERRIDES = {
    "api.stlouisfed.org": "https://fred.stlouisfed.org/",
    "api.bls.gov": "https://www.bls.gov/",
    "api.eia.gov": "https://www.eia.gov/",
    "api.fiscaldata.treasury.gov": "https://fiscaldata.treasury.gov/",
    "data360api.worldbank.org": "https://data360.worldbank.org/",
    "feeds.reuters.com": "https://www.reuters.com/",
    "feeds.bloomberg.com": "https://www.bloomberg.com/",
    "feeds.a.dj.com": "https://www.wsj.com/",
    "feeds.content.dowjones.io": "https://www.wsj.com/",
    "rss.nytimes.com": "https://www.nytimes.com/",
    "feeds.ft.com": "https://www.ft.com/",
    "www.jodidata.org": "https://www.jodidata.org/",
}


def site_url(feed_url: str, source_name: str = "") -> str:
    """Derive a clean, safe public http/https homepage URL for 'Open source site'."""
    raw = (feed_url or "").strip()
    if not raw:
        return ""
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    host = parsed.netloc.lower()
    if host in _SITE_OVERRIDES:
        return _SITE_OVERRIDES[host]
    if host == "news.google.com" and "federal reserve" in (source_name or "").lower():
        return "https://www.federalreserve.gov/"
    if host == "www.federalregister.gov":
        return "https://www.federalregister.gov/"
    return f"{parsed.scheme}://{parsed.netloc}/"


_COVERAGE_CACHE = {"key": None, "data": None}


def build_coverage_data(sources=None) -> dict:
    """Build JSON-serializable pillar -> category -> source tree for enabled sources only.

    When reading live config.SOURCES_FILE (sources=None), caches the built payload keyed by
    (path, st_mtime_ns, st_size) so reruns skip re-parsing sources.yaml until it changes.
    """
    cache_key = None
    if sources is None:
        path = config.SOURCES_FILE
        try:
            st_info = path.stat()
            cache_key = (str(path), st_info.st_mtime_ns, st_info.st_size)
            if _COVERAGE_CACHE["key"] == cache_key and _COVERAGE_CACHE["data"] is not None:
                return _COVERAGE_CACHE["data"]
        except OSError:
            cache_key = None
        sources = config.load_sources(include_disabled=False)
    else:
        sources = [s for s in sources if s.get("enabled", True)]

    grouped = {}
    all_cats = set()
    news_count = 0
    research_count = 0

    for s in sources:
        cat = (s.get("category") or "Uncategorized").strip()
        pillar = CATEGORY_TO_PILLAR.get(cat, "Other")
        stype = "research" if str(s.get("type", "news")).lower().startswith("res") else "news"
        if stype == "research":
            research_count += 1
        else:
            news_count += 1
        all_cats.add(cat)
        grouped.setdefault(pillar, {}).setdefault(cat, []).append({
            "name": s["name"],
            "category": cat,
            "pillar": pillar,
            "type": stype,
            "paywalled": bool(s.get("paywalled", False)),
            "site_url": site_url(s.get("feed_url", ""), s["name"]),
        })

    ordered_pillars = [p for p in PILLAR_ORDER if p in grouped]
    for p in sorted(grouped):
        if p not in ordered_pillars:
            ordered_pillars.append(p)

    pillars_out = []
    max_pillar_count = max(
        (sum(len(v) for v in grouped[p].values()) for p in ordered_pillars),
        default=1,
    )

    for p in ordered_pillars:
        cats_map = grouped[p]
        pref_order = PILLAR_CATEGORIES.get(p, [])
        cat_names = [c for c in pref_order if c in cats_map] + sorted(
            c for c in cats_map if c not in pref_order
        )
        cats_out = []
        p_total = 0
        for c in cat_names:
            cat_sources = sorted(cats_map[c], key=lambda x: x["name"].lower())
            p_total += len(cat_sources)
            cats_out.append({
                "name": c,
                "count": len(cat_sources),
                "sources": cat_sources,
            })
        pillars_out.append({
            "name": p,
            "color": PILLAR_COLORS.get(p, PILLAR_COLORS["Other"]),
            "count": p_total,
            "bar_pct": round((p_total / max_pillar_count) * 100, 1) if max_pillar_count else 0,
            "single_category": len(cats_out) == 1,
            "categories": cats_out,
        })

    result = {
        "total_sources": len(sources),
        "total_categories": len(all_cats),
        "news_count": news_count,
        "research_count": research_count,
        "pillars": pillars_out,
    }
    if cache_key is not None:
        _COVERAGE_CACHE["key"] = cache_key
        _COVERAGE_CACHE["data"] = result
    return result


_COMPONENT_HTML = """<div id="cm-root" class="cm-wrap"></div>"""

_COMPONENT_CSS = """
:host {
  display: block;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Inter, sans-serif;
  color: #d1d4dc;
  background: transparent;
}
* { box-sizing: border-box; }
.cm-wrap {
  width: 100%;
  color: #d1d4dc;
  position: relative;
}
.cm-header {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px 14px;
  padding: 12px 14px;
  background: #171b26;
  border: 1px solid #2a2e39;
  border-radius: 8px;
  margin-bottom: 12px;
}
.cm-title-block {
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.cm-title {
  font-size: 15px;
  font-weight: 600;
  color: #e6e9f0;
  letter-spacing: -0.01em;
}
.cm-stats {
  font-size: 12.5px;
  color: #9598a1;
}
.cm-stats strong { color: #d1d4dc; font-weight: 600; }
.cm-controls {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  width: 100%;
}
.cm-search-box {
  position: relative;
  flex: 1 1 220px;
  min-width: 180px;
}
.cm-search {
  width: 100%;
  height: 38px;
  padding: 0 32px 0 12px;
  background: #131722;
  border: 1px solid #2a2e39;
  border-radius: 6px;
  color: #e6e9f0;
  font-size: 13.5px;
  outline: none;
}
.cm-search:focus { border-color: #2962ff; }
.cm-search::placeholder { color: #6c7385; }
.cm-clear {
  position: absolute;
  right: 6px;
  top: 50%;
  transform: translateY(-50%);
  width: 24px;
  height: 24px;
  border: none;
  background: #232836;
  color: #9598a1;
  border-radius: 50%;
  cursor: pointer;
  font-size: 13px;
  line-height: 1;
  display: none;
  align-items: center;
  justify-content: center;
}
.cm-clear.show { display: inline-flex; }
.cm-clear:hover { color: #ffffff; background: #2f3648; }
.cm-pills {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}
.cm-pill {
  height: 34px;
  padding: 0 12px;
  border-radius: 17px;
  border: 1px solid #2a2e39;
  background: #1e222d;
  color: #9598a1;
  font-size: 12.5px;
  font-weight: 500;
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  transition: background 0.12s, border-color 0.12s, color 0.12s;
}
.cm-pill:hover { border-color: #434b5e; color: #e6e9f0; }
.cm-pill.active {
  background: #2962ff;
  border-color: #2962ff;
  color: #ffffff;
}
.cm-pill-count {
  font-size: 11.5px;
  opacity: 0.85;
}
.cm-legend-actions {
  display: flex;
  align-items: center;
  gap: 14px;
  margin-left: auto;
  font-size: 12px;
  color: #9598a1;
}
.cm-legend-item {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}
.cm-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  flex: 0 0 auto;
  display: inline-block;
}
.cm-dot.news { background: #4f7fc4; }
.cm-dot.research { background: #c9a227; }
.cm-link-btn {
  background: none;
  border: none;
  color: #7c9ce0;
  font-size: 12px;
  cursor: pointer;
  padding: 2px 4px;
}
.cm-link-btn:hover { color: #b5cbff; text-decoration: underline; }
.cm-search-meta {
  font-size: 12px;
  color: #9598a1;
  margin: 0 0 10px 2px;
  display: none;
}
.cm-search-meta.show { display: block; }
.cm-empty {
  padding: 28px 16px;
  text-align: center;
  color: #9598a1;
  background: #171b26;
  border: 1px solid #2a2e39;
  border-radius: 8px;
  font-size: 13.5px;
}

/* Tree container */
.cm-tree {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.cm-pillar {
  background: #171b26;
  border: 1px solid #2a2e39;
  border-radius: 8px;
  overflow: hidden;
}
.cm-pillar-btn {
  width: 100%;
  min-height: 52px;
  padding: 10px 14px 10px 16px;
  background: transparent;
  border: none;
  color: #e6e9f0;
  cursor: pointer;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  text-align: left;
  position: relative;
}
.cm-pillar-btn:hover { background: #1e2330; }
.cm-pillar-accent {
  position: absolute;
  left: 0;
  top: 0;
  bottom: 0;
  width: 4px;
}
.cm-pillar-main {
  flex: 1 1 auto;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 5px;
}
.cm-pillar-top {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
}
.cm-pillar-name {
  font-size: 14px;
  font-weight: 600;
  color: #e6e9f0;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.cm-pillar-sub {
  display: flex;
  align-items: center;
  gap: 10px;
  font-size: 11.5px;
  color: #848b9c;
}
.cm-bar-track {
  flex: 1 1 80px;
  max-width: 180px;
  height: 4px;
  background: #252a38;
  border-radius: 2px;
  overflow: hidden;
}
.cm-bar-fill {
  height: 100%;
  border-radius: 2px;
}
.cm-pillar-right {
  display: inline-flex;
  align-items: center;
  gap: 10px;
  flex: 0 0 auto;
}
.cm-count {
  font-size: 12.5px;
  font-weight: 600;
  color: #9598a1;
  min-width: 20px;
  text-align: right;
}
.cm-toggle {
  width: 24px;
  height: 24px;
  border-radius: 4px;
  border: 1px solid #2e3444;
  background: #131722;
  color: #9598a1;
  font-size: 14px;
  line-height: 1;
  display: inline-flex;
  align-items: center;
  justify-content: center;
}
.cm-pillar-body {
  padding: 4px 12px 12px 20px;
  border-top: 1px solid #232836;
  background: #131722;
}

/* Vertical indented connector tree */
.cm-branch-list {
  position: relative;
  padding-left: 14px;
  border-left: 1px solid #2a2e39;
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.cm-cat {
  position: relative;
}
.cm-cat::before {
  content: "";
  position: absolute;
  left: -14px;
  top: 21px;
  width: 14px;
  height: 1px;
  background: #2a2e39;
}
.cm-cat-btn {
  width: 100%;
  min-height: 44px;
  padding: 8px 12px;
  background: #1b202c;
  border: 1px solid #2a2e39;
  border-radius: 6px;
  color: #d1d4dc;
  cursor: pointer;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  text-align: left;
  font-size: 13px;
  font-weight: 500;
}
.cm-cat-btn:hover { background: #222838; border-color: #3a4154; }
.cm-cat-sources {
  margin-top: 6px;
  margin-left: 14px;
  padding-left: 14px;
  border-left: 1px solid #2a2e39;
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.cm-src-row {
  position: relative;
  width: 100%;
  min-height: 44px;
  padding: 8px 12px;
  background: #181c27;
  border: 1px solid #252a37;
  border-radius: 6px;
  color: #d1d4dc;
  cursor: pointer;
  display: flex;
  align-items: center;
  gap: 9px;
  text-align: left;
  font-size: 13px;
  transition: background 0.1s, border-color 0.1s;
}
.cm-src-row::before {
  content: "";
  position: absolute;
  left: -15px;
  top: 50%;
  width: 14px;
  height: 1px;
  background: #2a2e39;
}
.cm-src-row:hover {
  background: #212737;
  border-color: #3c455c;
  color: #ffffff;
}
.cm-src-row.selected {
  background: #1d2945;
  border-color: #2962ff;
  color: #ffffff;
}
.cm-src-name {
  flex: 1 1 auto;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.cm-paywall {
  font-size: 11px;
  color: #8b93a7;
  border: 1px solid #2e3444;
  border-radius: 3px;
  padding: 1px 6px;
  flex: 0 0 auto;
}
.cm-mark {
  background: rgba(41, 98, 255, 0.35);
  color: #ffffff;
  border-radius: 2px;
  padding: 0 1px;
}

/* Desktop multi-column tree layout (>= 860px) */
@media (min-width: 860px) {
  .cm-cat-sources {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(280px, 1fr));
    gap: 6px;
    border-left: 1px solid #2a2e39;
  }
  .cm-cat-sources .cm-src-row::before { display: none; }
  .cm-src-row { min-height: 36px; padding: 6px 10px; }
  .cm-cat-btn { min-height: 38px; padding: 7px 12px; }
  .cm-pillar-btn { min-height: 46px; }
}

/* Detail panel / mobile bottom sheet */
.cm-sheet {
  position: sticky;
  bottom: 8px;
  margin-top: 12px;
  background: #1a1f2c;
  border: 1px solid #35415e;
  border-radius: 10px;
  padding: 14px 16px;
  box-shadow: 0 10px 30px rgba(0, 0, 0, 0.55);
  display: none;
  z-index: 20;
}
.cm-sheet.show { display: block; }
.cm-sheet-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 10px;
  margin-bottom: 10px;
}
.cm-sheet-crumb {
  font-size: 11.5px;
  color: #8b93a7;
  margin-bottom: 2px;
}
.cm-sheet-title {
  font-size: 15px;
  font-weight: 600;
  color: #f0f3fa;
}
.cm-sheet-close {
  width: 28px;
  height: 28px;
  border-radius: 6px;
  border: 1px solid #2e3444;
  background: #131722;
  color: #9598a1;
  cursor: pointer;
  font-size: 15px;
  line-height: 1;
}
.cm-sheet-close:hover { color: #ffffff; border-color: #465069; }
.cm-sheet-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 12px 20px;
  font-size: 12.5px;
  color: #9598a1;
  padding: 8px 0 12px;
  border-top: 1px solid #262c3b;
  border-bottom: 1px solid #262c3b;
  margin-bottom: 12px;
}
.cm-meta-val {
  color: #e6e9f0;
  font-weight: 500;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  margin-left: 6px;
}
.cm-sheet-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
.cm-btn-primary {
  flex: 1 1 180px;
  min-height: 44px;
  padding: 0 14px;
  border-radius: 7px;
  border: none;
  background: #2962ff;
  color: #ffffff;
  font-size: 13.5px;
  font-weight: 600;
  cursor: pointer;
}
.cm-btn-primary:hover { background: #1e53e5; }
.cm-btn-secondary {
  flex: 1 1 160px;
  min-height: 44px;
  padding: 0 14px;
  border-radius: 7px;
  border: 1px solid #363e52;
  background: #131722;
  color: #d1d4dc;
  font-size: 13.5px;
  font-weight: 500;
  text-decoration: none;
  display: inline-flex;
  align-items: center;
  justify-content: center;
}
.cm-btn-secondary:hover { background: #1f2536; color: #ffffff; }
"""

_COMPONENT_JS = r"""
export default function(component) {
  const { data, parentElement, setTriggerValue } = component;
  const root = parentElement.querySelector("#cm-root");
  if (!root || !data) return;

  const state = {
    query: "",
    typeFilter: "all",
    openPillars: new Set(),
    openCats: new Set(),
    selected: null,
  };

  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function appendHighlighted(container, text, q) {
    if (!q) {
      container.textContent = text;
      return;
    }
    const lower = text.toLowerCase();
    const ql = q.toLowerCase();
    let idx = 0;
    let hit = lower.indexOf(ql, idx);
    if (hit === -1) {
      container.textContent = text;
      return;
    }
    while (hit !== -1) {
      if (hit > idx) {
        container.appendChild(document.createTextNode(text.slice(idx, hit)));
      }
      container.appendChild(el("span", "cm-mark", text.slice(hit, hit + ql.length)));
      idx = hit + ql.length;
      hit = lower.indexOf(ql, idx);
    }
    if (idx < text.length) {
      container.appendChild(document.createTextNode(text.slice(idx)));
    }
  }

  function matchesFilter(src, q) {
    if (state.typeFilter !== "all" && src.type !== state.typeFilter) return false;
    if (!q) return true;
    const ql = q.toLowerCase();
    return (
      src.name.toLowerCase().includes(ql) ||
      src.category.toLowerCase().includes(ql) ||
      src.pillar.toLowerCase().includes(ql)
    );
  }

  function computeFiltered() {
    const q = state.query.trim();
    const pillars = [];
    let totalMatches = 0;
    for (const p of data.pillars) {
      const cats = [];
      let pCount = 0;
      for (const c of p.categories) {
        const srcs = c.sources.filter((s) => matchesFilter(s, q));
        if (srcs.length) {
          cats.push({ name: c.name, count: srcs.length, sources: srcs });
          pCount += srcs.length;
        }
      }
      if (pCount > 0) {
        pillars.push({
          ...p,
          filteredCount: pCount,
          filteredCategories: cats,
        });
        totalMatches += pCount;
      }
    }
    return { pillars, totalMatches, hasQuery: q.length > 0, q };
  }

  function buildSourceRow(src, q) {
    const isSel = state.selected && state.selected.name === src.name;
    const btn = el("button", "cm-src-row" + (isSel ? " selected" : ""));
    btn.type = "button";
    btn.appendChild(el("span", "cm-dot " + src.type));
    const nameSpan = el("span", "cm-src-name");
    appendHighlighted(nameSpan, src.name, q);
    btn.appendChild(nameSpan);
    if (src.paywalled) {
      btn.appendChild(el("span", "cm-paywall", "Headlines"));
    }
    btn.addEventListener("click", () => {
      state.selected = src;
      renderTreeAndSheet();
    });
    return btn;
  }

  // Build static shell once so the search input keeps focus while typing
  root.innerHTML = "";
  const header = el("div", "cm-header");
  const titleBlock = el("div", "cm-title-block");
  titleBlock.appendChild(el("div", "cm-title", "Catalyst Economic Coverage Map"));
  const statsDiv = el("div", "cm-stats");
  statsDiv.appendChild(el("strong", "", data.total_sources + " Active Sources"));
  statsDiv.appendChild(document.createTextNode(" \u00b7 " + data.total_categories + " Categories \u00b7 " + data.news_count + " News \u00b7 " + data.research_count + " Research"));
  titleBlock.appendChild(statsDiv);
  header.appendChild(titleBlock);

  const controls = el("div", "cm-controls");
  const searchBox = el("div", "cm-search-box");
  const searchInput = el("input", "cm-search");
  searchInput.type = "text";
  searchInput.placeholder = "Search " + data.total_sources + " sources or topics...";
  searchInput.setAttribute("aria-label", "Search sources or topics");
  const clearBtn = el("button", "cm-clear", "\u00d7");
  clearBtn.type = "button";
  clearBtn.title = "Clear search";
  searchBox.appendChild(searchInput);
  searchBox.appendChild(clearBtn);
  controls.appendChild(searchBox);

  const pillsDiv = el("div", "cm-pills");
  const pillDefs = [
    { id: "all", label: "All", count: data.total_sources },
    { id: "news", label: "News", count: data.news_count },
    { id: "research", label: "Research", count: data.research_count },
  ];
  const pillButtons = {};
  for (const pd of pillDefs) {
    const b = el("button", "cm-pill" + (pd.id === "all" ? " active" : ""));
    b.type = "button";
    b.appendChild(document.createTextNode(pd.label));
    b.appendChild(el("span", "cm-pill-count", pd.count));
    b.addEventListener("click", () => {
      state.typeFilter = pd.id;
      for (const key of Object.keys(pillButtons)) {
        pillButtons[key].classList.toggle("active", key === pd.id);
      }
      renderTreeAndSheet();
    });
    pillButtons[pd.id] = b;
    pillsDiv.appendChild(b);
  }
  controls.appendChild(pillsDiv);

  const legendActions = el("div", "cm-legend-actions");
  const lNews = el("span", "cm-legend-item");
  lNews.appendChild(el("span", "cm-dot news"));
  lNews.appendChild(document.createTextNode("News"));
  const lRes = el("span", "cm-legend-item");
  lRes.appendChild(el("span", "cm-dot research"));
  lRes.appendChild(document.createTextNode("Research"));
  const expandAllBtn = el("button", "cm-link-btn", "Expand all");
  expandAllBtn.type = "button";
  expandAllBtn.addEventListener("click", () => {
    for (const p of data.pillars) {
      state.openPillars.add(p.name);
      for (const c of p.categories) state.openCats.add(p.name + "::" + c.name);
    }
    renderTreeAndSheet();
  });
  const collapseAllBtn = el("button", "cm-link-btn", "Collapse all");
  collapseAllBtn.type = "button";
  collapseAllBtn.addEventListener("click", () => {
    state.openPillars.clear();
    state.openCats.clear();
    renderTreeAndSheet();
  });
  legendActions.appendChild(lNews);
  legendActions.appendChild(lRes);
  legendActions.appendChild(expandAllBtn);
  legendActions.appendChild(collapseAllBtn);
  controls.appendChild(legendActions);

  header.appendChild(controls);
  root.appendChild(header);

  const searchMeta = el("div", "cm-search-meta");
  root.appendChild(searchMeta);

  const treeContainer = el("div", "cm-tree");
  root.appendChild(treeContainer);

  const sheet = el("div", "cm-sheet");
  root.appendChild(sheet);

  searchInput.addEventListener("input", () => {
    state.query = searchInput.value;
    clearBtn.classList.toggle("show", state.query.length > 0);
    renderTreeAndSheet();
  });
  clearBtn.addEventListener("click", () => {
    state.query = "";
    searchInput.value = "";
    clearBtn.classList.remove("show");
    searchInput.focus();
    renderTreeAndSheet();
  });

  function renderSheet() {
    sheet.innerHTML = "";
    const src = state.selected;
    if (!src) {
      sheet.classList.remove("show");
      return;
    }
    sheet.classList.add("show");
    const head = el("div", "cm-sheet-head");
    const titles = el("div");
    titles.appendChild(el("div", "cm-sheet-crumb", src.pillar + " \u203a " + src.category));
    titles.appendChild(el("div", "cm-sheet-title", src.name));
    const closeBtn = el("button", "cm-sheet-close", "\u00d7");
    closeBtn.type = "button";
    closeBtn.title = "Close";
    closeBtn.addEventListener("click", () => {
      state.selected = null;
      renderTreeAndSheet();
    });
    head.appendChild(titles);
    head.appendChild(closeBtn);
    sheet.appendChild(head);

    const meta = el("div", "cm-sheet-meta");
    const typeWrap = el("span", "", "Type:");
    const typeVal = el("span", "cm-meta-val");
    typeVal.appendChild(el("span", "cm-dot " + src.type));
    typeVal.appendChild(document.createTextNode(src.type === "research" ? "Research" : "News"));
    typeWrap.appendChild(typeVal);
    meta.appendChild(typeWrap);

    if (src.paywalled) {
      const pwWrap = el("span", "", "Access:");
      pwWrap.appendChild(el("span", "cm-meta-val", "Paywalled (headlines & summary)"));
      meta.appendChild(pwWrap);
    }
    sheet.appendChild(meta);

    const actions = el("div", "cm-sheet-actions");
    const filterBtn = el("button", "cm-btn-primary", "Filter feed by source");
    filterBtn.type = "button";
    filterBtn.addEventListener("click", () => {
      setTriggerValue("filter_source", { name: src.name, type: src.type });
    });
    actions.appendChild(filterBtn);

    if (src.site_url && (src.site_url.startsWith("https://") || src.site_url.startsWith("http://"))) {
      const siteLink = el("a", "cm-btn-secondary", "Open source site");
      siteLink.href = src.site_url;
      siteLink.target = "_blank";
      siteLink.rel = "noopener noreferrer";
      actions.appendChild(siteLink);
    }
    sheet.appendChild(actions);
  }

  function renderTreeAndSheet() {
    const { pillars, totalMatches, hasQuery, q } = computeFiltered();
    treeContainer.innerHTML = "";

    if (hasQuery) {
      searchMeta.textContent =
        totalMatches +
        (totalMatches === 1 ? " match" : " matches") +
        " in " +
        pillars.length +
        (pillars.length === 1 ? " pillar" : " pillars") +
        " \u00b7 branches auto-expanded";
      searchMeta.classList.add("show");
    } else {
      searchMeta.classList.remove("show");
    }

    if (!pillars.length) {
      treeContainer.appendChild(el("div", "cm-empty", "No sources match your search or filter."));
      renderSheet();
      return;
    }

    for (const p of pillars) {
      const isOpen = hasQuery || state.openPillars.has(p.name);
      const card = el("div", "cm-pillar");
      const btn = el("button", "cm-pillar-btn");
      btn.type = "button";

      const accent = el("span", "cm-pillar-accent");
      accent.style.background = p.color;
      btn.appendChild(accent);

      const main = el("div", "cm-pillar-main");
      const top = el("div", "cm-pillar-top");
      const nameEl = el("span", "cm-pillar-name");
      appendHighlighted(nameEl, p.name, q);
      top.appendChild(nameEl);
      main.appendChild(top);

      const sub = el("div", "cm-pillar-sub");
      const catCount = p.filteredCategories.length;
      const catLabel = p.single_category
        ? (p.filteredCount === 1 ? "1 source" : p.filteredCount + " sources")
        : (catCount === 1 ? "1 category" : catCount + " categories");
      sub.appendChild(el("span", "", catLabel));

      const barTrack = el("div", "cm-bar-track");
      const barFill = el("div", "cm-bar-fill");
      barFill.style.width = p.bar_pct + "%";
      barFill.style.background = p.color;
      barTrack.appendChild(barFill);
      sub.appendChild(barTrack);
      main.appendChild(sub);
      btn.appendChild(main);

      const right = el("div", "cm-pillar-right");
      right.appendChild(el("span", "cm-count", p.filteredCount));
      right.appendChild(el("span", "cm-toggle", isOpen ? "\u2212" : "+"));
      btn.appendChild(right);

      btn.addEventListener("click", () => {
        if (state.openPillars.has(p.name)) {
          state.openPillars.delete(p.name);
        } else {
          state.openPillars.add(p.name);
        }
        renderTreeAndSheet();
      });
      card.appendChild(btn);

      if (isOpen) {
        const body = el("div", "cm-pillar-body");
        if (p.single_category && p.filteredCategories.length === 1) {
          // Skip redundant 1-to-1 category row (e.g. Central Banks, Research & Think Tanks)
          const srcList = el("div", "cm-cat-sources");
          srcList.style.marginLeft = "0";
          for (const src of p.filteredCategories[0].sources) {
            srcList.appendChild(buildSourceRow(src, q));
          }
          body.appendChild(srcList);
        } else {
          const branchList = el("div", "cm-branch-list");
          for (const c of p.filteredCategories) {
            const cKey = p.name + "::" + c.name;
            const cOpen = hasQuery || state.openCats.has(cKey);
            const catDiv = el("div", "cm-cat");
            const catBtn = el("button", "cm-cat-btn");
            catBtn.type = "button";
            const catTitle = el("span");
            appendHighlighted(catTitle, c.name, q);
            catBtn.appendChild(catTitle);
            const cRight = el("span", "cm-pillar-right");
            cRight.appendChild(el("span", "cm-count", c.count));
            cRight.appendChild(el("span", "cm-toggle", cOpen ? "\u2212" : "+"));
            catBtn.appendChild(cRight);
            catBtn.addEventListener("click", () => {
              if (state.openCats.has(cKey)) {
                state.openCats.delete(cKey);
              } else {
                state.openCats.add(cKey);
              }
              renderTreeAndSheet();
            });
            catDiv.appendChild(catBtn);

            if (cOpen) {
              const srcList = el("div", "cm-cat-sources");
              for (const src of c.sources) {
                srcList.appendChild(buildSourceRow(src, q));
              }
              catDiv.appendChild(srcList);
            }
            branchList.appendChild(catDiv);
          }
          body.appendChild(branchList);
        }
        card.appendChild(body);
      }
      treeContainer.appendChild(card);
    }

    renderSheet();
  }

  renderTreeAndSheet();
}
"""

_COMPONENT = None


def _get_component():
    global _COMPONENT
    if _COMPONENT is None:
        import streamlit as st
        _COMPONENT = st.components.v2.component(
            "catalyst_sources_map",
            html=_COMPONENT_HTML,
            css=_COMPONENT_CSS,
            js=_COMPONENT_JS,
            isolate_styles=True,
        )
    return _COMPONENT


def _on_filter_source_change():
    """Pre-rerun callback: capture clicked source so app.py switches tabs in a single rerun."""
    import streamlit as st
    state = st.session_state.get("sources_coverage_map")
    picked = state.get("filter_source") if isinstance(state, dict) else getattr(state, "filter_source", None)
    if isinstance(picked, dict) and picked.get("name"):
        st.session_state["_jump_to_source"] = {
            "name": str(picked["name"]),
            "type": "research" if str(picked.get("type", "")).lower().startswith("res") else "news",
        }


def render(sources=None):
    """Render the interactive Sources coverage map."""
    data = build_coverage_data(sources)
    comp = _get_component()
    comp(data=data, key="sources_coverage_map", on_filter_source_change=_on_filter_source_change)
