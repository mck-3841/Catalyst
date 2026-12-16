"""The 11 standard stock market sectors, the ETF that tracks each one (used by the Prediction
check), and words that point to each sector (used when an older analysis has no sector list)."""
import json
import re

SECTORS = {
    "Energy": ("XLE", "energy oil gas crude brent wti lng refin pipeline opec coal petroleum drilling"),
    "Materials": ("XLB", "materials chemical chemicals mining metals steel copper aluminum lithium gold "
                         "fertilizer paper packaging minerals"),
    "Industrials": ("XLI", "industrials industrial manufacturing aerospace defense airline airlines "
                           "freight logistics shipping railroad machinery construction transportation"),
    "Consumer Discretionary": ("XLY", "consumer discretionary retail retailers autos automakers apparel "
                                      "restaurants hotels travel leisure e-commerce housing homebuilders"),
    "Consumer Staples": ("XLP", "consumer staples food beverage grocery household tobacco agriculture"),
    "Health Care": ("XLV", "health care healthcare pharma pharmaceutical biotech hospitals medical drug "
                           "insurers medicare medicaid"),
    "Financials": ("XLF", "financials financial banks banking bank lenders insurance insurers asset "
                          "brokers credit payments fintech"),
    "Information Technology": ("XLK", "information technology tech semiconductor semiconductors chips "
                                      "software hardware cloud ai data center data centers cybersecurity"),
    "Communication Services": ("XLC", "communication services telecom telecommunications media "
                                      "advertising broadband wireless streaming social"),
    "Utilities": ("XLU", "utilities utility electricity power grid transmission renewable renewables "
                         "solar wind nuclear"),
    "Real Estate": ("XLRE", "real estate reit reits property commercial property mortgage"),
}
BENCHMARK = "SPY"
NAMES = list(SECTORS)


def etf(sector):
    return SECTORS.get(sector, (None,))[0]


def normalise(tags):
    """Map whatever the AI returned onto the 11 official names."""
    alias = {"technology": "Information Technology", "tech": "Information Technology",
             "it": "Information Technology", "healthcare": "Health Care", "financial": "Financials",
             "communications": "Communication Services", "telecom": "Communication Services"}
    out = []
    for t in tags or []:
        t = str(t).strip().lower()
        name = alias.get(t) or next((n for n in NAMES if n.lower() == t), None)
        if name is None and len(t) >= 5:
            name = next((n for n in NAMES if t in n.lower() or n.lower() in t), None)
        if name and name not in out:
            out.append(name)
    return out


_PATTERNS = {name: re.compile(r"\b(" + "|".join(re.escape(w) for w in words.split()) + r")\b", re.I)
             for name, (_, words) in SECTORS.items()}


def guess(text):
    """Sectors mentioned in free text (fallback for older analyses)."""
    return [name for name, p in _PATTERNS.items() if p.search(text or "")]


def tags_for(row):
    """Sector list for an analysis row (uses the AI's list if present, else a keyword guess)."""
    raw = row.get("sector_tags") if hasattr(row, "get") else None
    if raw and isinstance(raw, str):
        try:
            tags = normalise(json.loads(raw))
            if tags:
                return tags
        except ValueError:
            pass
    return guess(f"{row.get('market_sectors') or ''}")
