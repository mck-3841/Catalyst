"""Which stocks, ETFs and commodities does an article talk about?

Used in two places:
  * scan.py: the AI returns a list of Yahoo Finance symbols for each article ("tickers"); we clean it
    up here and add anything obvious found in the text (commodity names, well-known companies).
  * the dashboard: older articles analysed before this feature have no list, so their symbols are
    worked out from the text that is already stored. No AI call, no cost.

Symbols are only *candidates*. quotes.py checks each one with Yahoo; symbols Yahoo doesn't know are
dropped, so a wrong guess just means no chart.
"""
import json
import re

MAX_SYMBOLS = 6          # most symbols kept per article (the dashboard shows 3, the rest in an expander)

# ---- commodities: words in the text -> Yahoo Finance futures symbol ----
COMMODITIES = {
    "CL=F": ("Crude oil (WTI)", r"crude(?: oil)?|WTI|West Texas|oil prices?|price of oil|oil futures"),
    "BZ=F": ("Brent crude", r"Brent"),
    "NG=F": ("Natural gas", r"natural[- ]gas|Henry Hub|LNG"),
    "GC=F": ("Gold", r"gold"),
    "SI=F": ("Silver", r"silver"),
    "HG=F": ("Copper", r"copper"),
    "PL=F": ("Platinum", r"platinum"),
    "PA=F": ("Palladium", r"palladium"),
    "ALI=F": ("Aluminum", r"aluminum|aluminium"),
    "ZW=F": ("Wheat", r"wheat"),
    "ZC=F": ("Corn", r"corn"),
    "ZS=F": ("Soybeans", r"soybeans?"),
    "KC=F": ("Coffee", r"coffee"),
    "SB=F": ("Sugar", r"sugar"),
    "CC=F": ("Cocoa", r"cocoa"),
    "CT=F": ("Cotton", r"cotton"),
    "BTC-USD": ("Bitcoin", r"bitcoin|BTC"),
    "ETH-USD": ("Ethereum", r"ethereum|ether"),
}
_COMMODITY_RX = {sym: re.compile(r"\b(?:" + pat + r")\b", re.I) for sym, (_, pat) in COMMODITIES.items()}
_COMMODITY_RX["BTC-USD"] = re.compile(r"\b(?i:bitcoin)\b|\bBTC\b")      # BTC only in capitals
_COMMODITY_RX["NG=F"] = re.compile(r"\b(?i:natural[- ]gas|Henry Hub)\b|\bLNG\b")
_COMMODITY_RX["CL=F"] = re.compile(r"\b(?i:crude(?: oil)?|West Texas|oil prices?|price of oil|oil futures)\b|\bWTI\b")
_COMMODITY_RX["BZ=F"] = re.compile(r"\bBrent\b")

# ---- names the AI (or a person) might use instead of a symbol ----
ALIASES = {
    "crude": "CL=F", "crude oil": "CL=F", "wti": "CL=F", "oil": "CL=F", "wti crude": "CL=F", "west texas": "CL=F",
    "brent": "BZ=F", "brent crude": "BZ=F", "natural gas": "NG=F", "gas": "NG=F", "lng": "NG=F",
    "gold": "GC=F", "silver": "SI=F", "copper": "HG=F", "platinum": "PL=F", "palladium": "PA=F",
    "aluminum": "ALI=F", "aluminium": "ALI=F", "wheat": "ZW=F", "corn": "ZC=F", "soybean": "ZS=F",
    "soybeans": "ZS=F", "coffee": "KC=F", "sugar": "SB=F", "cocoa": "CC=F", "cotton": "CT=F",
    "bitcoin": "BTC-USD", "btc": "BTC-USD", "ethereum": "ETH-USD", "eth": "ETH-USD",
    "s&p 500": "^GSPC", "s&p500": "^GSPC", "spx": "^GSPC", "sp500": "^GSPC", "nasdaq": "^IXIC",
    "nasdaq composite": "^IXIC", "dow": "^DJI", "dow jones": "^DJI", "vix": "^VIX",
    "10-year yield": "^TNX", "us 10-year yield": "^TNX", "dollar index": "DX-Y.NYB", "dxy": "DX-Y.NYB",
    "us dollar index": "DX-Y.NYB",
}
NICE_NAMES = {sym: label for sym, (label, _) in COMMODITIES.items()}
NICE_NAMES.update({"^GSPC": "S&P 500", "^IXIC": "Nasdaq Composite", "^DJI": "Dow Jones", "^VIX": "VIX",
                   "^TNX": "US 10-yr yield", "DX-Y.NYB": "US dollar index"})

# ---- well-known companies: name as normally written (capitals matter) -> symbol ----
COMPANIES = {
    "Apple": "AAPL", "Microsoft": "MSFT", "Nvidia": "NVDA", "NVIDIA": "NVDA", "Amazon": "AMZN",
    "Alphabet": "GOOGL", "Google": "GOOGL", "Meta Platforms": "META", "Facebook": "META", "Tesla": "TSLA",
    "Broadcom": "AVGO", "Oracle": "ORCL", "Salesforce": "CRM", "Adobe": "ADBE", "Netflix": "NFLX",
    "AMD": "AMD", "Advanced Micro Devices": "AMD", "Intel": "INTC", "Qualcomm": "QCOM", "Micron": "MU",
    "IBM": "IBM", "Cisco": "CSCO", "Palantir": "PLTR", "Uber": "UBER", "Airbnb": "ABNB",
    "TSMC": "TSM", "Taiwan Semiconductor": "TSM", "ASML": "ASML", "Samsung": "005930.KS", "Sony": "SONY",
    "Alibaba": "BABA", "Tencent": "TCEHY", "Toyota": "TM", "Honda": "HMC", "Ford Motor": "F",
    "General Motors": "GM", "Rivian": "RIVN", "Lucid": "LCID", "Stellantis": "STLA",
    "JPMorgan": "JPM", "JPMorgan Chase": "JPM", "Bank of America": "BAC", "Citigroup": "C", "Citi": "C",
    "Wells Fargo": "WFC", "Goldman Sachs": "GS", "Morgan Stanley": "MS", "BlackRock": "BLK",
    "Charles Schwab": "SCHW", "American Express": "AXP", "Visa Inc": "V", "Mastercard": "MA",
    "PayPal": "PYPL", "Berkshire Hathaway": "BRK-B", "Capital One": "COF", "U.S. Bancorp": "USB",
    "PNC": "PNC", "Truist": "TFC", "Washington Trust": "WASH", "Coinbase": "COIN", "Robinhood": "HOOD",
    "Exxon": "XOM", "ExxonMobil": "XOM", "Exxon Mobil": "XOM", "Chevron": "CVX", "ConocoPhillips": "COP",
    "Occidental": "OXY", "Shell plc": "SHEL", "BP": "BP", "TotalEnergies": "TTE", "Schlumberger": "SLB",
    "Halliburton": "HAL", "Marathon Petroleum": "MPC", "Valero": "VLO", "Cheniere": "LNG",
    "Boeing": "BA", "Lockheed Martin": "LMT", "Raytheon": "RTX", "RTX": "RTX", "Northrop Grumman": "NOC",
    "General Dynamics": "GD", "General Electric": "GE", "GE Aerospace": "GE", "Caterpillar": "CAT",
    "Deere": "DE", "Honeywell": "HON", "3M": "MMM", "UPS": "UPS", "FedEx": "FDX",
    "Union Pacific": "UNP", "Delta Air Lines": "DAL", "United Airlines": "UAL", "American Airlines": "AAL",
    "Southwest Airlines": "LUV", "Airbus": "EADSY", "Carnival": "CCL",
    "Walmart": "WMT", "Costco": "COST", "Target Corp": "TGT", "Home Depot": "HD", "Lowe's": "LOW",
    "Nike": "NKE", "Starbucks": "SBUX", "McDonald's": "MCD", "Coca-Cola": "KO", "PepsiCo": "PEP",
    "Procter & Gamble": "PG", "Colgate": "CL", "Kraft Heinz": "KHC", "Mondelez": "MDLZ",
    "Tyson Foods": "TSN", "Altria": "MO", "Philip Morris": "PM", "Disney": "DIS", "Comcast": "CMCSA",
    "Verizon": "VZ", "AT&T": "T", "T-Mobile": "TMUS", "Warner Bros": "WBD", "Paramount": "PARA",
    "Pfizer": "PFE", "Johnson & Johnson": "JNJ", "Merck": "MRK", "Eli Lilly": "LLY", "Lilly": "LLY",
    "AbbVie": "ABBV", "Novo Nordisk": "NVO", "AstraZeneca": "AZN", "Moderna": "MRNA",
    "UnitedHealth": "UNH", "CVS": "CVS", "Cigna": "CI", "Medtronic": "MDT",
    "NextEra": "NEE", "Duke Energy": "DUK", "Southern Company": "SO", "First Solar": "FSLR",
    "Freeport-McMoRan": "FCX", "Newmont": "NEM", "Barrick": "GOLD", "Nucor": "NUE", "Alcoa": "AA",
    "Cleveland-Cliffs": "CLF", "U.S. Steel": "X", "Dow Inc": "DOW", "Albemarle": "ALB",
    "Rio Tinto": "RIO", "BHP": "BHP", "Vale": "VALE", "ArcelorMittal": "MT",
    "Zillow": "Z", "Prologis": "PLD", "Simon Property": "SPG", "Lennar": "LEN", "D.R. Horton": "DHI",
    "Spotify": "SPOT", "Shopify": "SHOP", "Snowflake": "SNOW", "CrowdStrike": "CRWD", "Zoom": "ZM",
    "Intuit": "INTU", "ServiceNow": "NOW", "Super Micro": "SMCI", "Arm Holdings": "ARM",
}
ETFS = ("SPY", "QQQ", "IWM", "GLD", "SLV", "USO", "UNG", "TLT", "HYG", "XLE", "XLF", "XLK", "XLV", "XLU",
        "XLI", "XLB", "XLP", "XLY", "XLC", "XLRE", "SMH", "KRE", "XBI", "XOP", "ITA", "ARKK")

_COMPANY_RX = re.compile(r"(?<![A-Za-z0-9])(" + "|".join(
    re.escape(n) for n in sorted(COMPANIES, key=len, reverse=True)) + r")(?:'s)?(?![A-Za-z0-9])")
_ETF_RX = re.compile(r"(?<![A-Za-z0-9$])\$?(" + "|".join(ETFS) + r")(?![A-Za-z0-9])")
_EXCH_RX = re.compile(r"\b(?:NYSE(?: American| Arca)?|NASDAQ|Nasdaq|AMEX|TSX|LSE|CBOE)\s*:\s*\$?([A-Z]{1,5}(?:[.-][A-Z])?)\b")
_CASHTAG_RX = re.compile(r"(?<![A-Za-z0-9$])\$([A-Z]{1,5})(?![A-Za-z0-9])")
_SYMBOL_OK = re.compile(r"^[\^A-Z0-9][A-Z0-9.\-=^]{0,11}$")


def clean_symbol(s):
    """One AI/user value -> a Yahoo-style symbol, or None if it can't be one."""
    if not isinstance(s, str):
        return None
    s = s.strip()
    if not s:
        return None
    alias = ALIASES.get(re.sub(r"\s+", " ", s.lower()))
    if alias:
        return alias
    s = s.lstrip("$").upper()
    s = re.sub(r"^(?:NYSE|NASDAQ|AMEX)\s*:\s*", "", s)
    return s if _SYMBOL_OK.match(s) else None


def normalise(values, limit=MAX_SYMBOLS):
    """Clean a list (or JSON text / comma text) of symbols: right format, no duplicates."""
    if isinstance(values, str):
        try:
            values = json.loads(values)
        except ValueError:
            values = re.split(r"[,;]", values)
    out = []
    for v in values or []:
        s = clean_symbol(v)
        if s and s not in out:
            out.append(s)
    return out[:limit]


def _watchlist():
    """Tickers and company names from settings.yaml's watchlist: [(regex, ticker)]"""
    try:
        import settings as S
        rows = S.load().get("watchlist") or []
    except Exception:
        return []
    out = []
    for w in rows:
        if isinstance(w, dict) and w.get("ticker"):
            tk = str(w["ticker"]).strip().upper()
            out.append((re.compile(r"(?<![A-Za-z0-9$])\$?" + re.escape(tk) + r"(?![A-Za-z0-9])"), tk))
            names = [str(n) for n in (w.get("names") or []) if str(n).strip()]
            if names:
                out.append((re.compile(r"\b(?:" + "|".join(re.escape(n) for n in names) + r")\b", re.I), str(w["ticker"]).strip().upper()))
    return out


def detect(primary, body="", limit=MAX_SYMBOLS):
    """Symbols mentioned in text. `primary` = headline + AI summary/notes (one mention is enough);
    `body` = the article text (a commodity or company needs 2+ mentions there). Most mentioned first."""
    primary, body = primary or "", body or ""
    score = {}

    def add(sym, n):
        if n >= 1:
            score[sym] = score.get(sym, 0) + n

    for sym, rx in _COMMODITY_RX.items():
        p, b = len(rx.findall(primary)), len(rx.findall(body))
        if p or b >= 2:
            add(sym, 3 * p + b)
    counts = {}
    for text, w in ((primary, 3), (body, 1)):
        for m in _COMPANY_RX.finditer(text):
            counts[COMPANIES[m.group(1)]] = counts.get(COMPANIES[m.group(1)], 0) + w
    for sym, c in counts.items():
        if c >= 2:                        # one passing mention deep in the text isn't enough
            add(sym, c)
    for text, w in ((primary, 3), (body, 1)):
        for rx in (_EXCH_RX, _CASHTAG_RX, _ETF_RX):
            for m in rx.finditer(text):
                add(m.group(1), w + 1)
    for rx, sym in _watchlist():
        n = 3 * len(rx.findall(primary)) + len(rx.findall(body))
        if n:
            add(sym, n)
    ranked = sorted(score, key=lambda s: -score[s])
    return normalise(ranked, limit)


def merge(*lists, limit=MAX_SYMBOLS):
    out = []
    for lst in lists:
        for s in normalise(lst, limit=50):
            if s not in out:
                out.append(s)
    return out[:limit]


def label(symbol):
    return NICE_NAMES.get(symbol, symbol)
