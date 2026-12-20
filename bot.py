"""Mr. Multibagger daily market posts.

Usage: python bot.py premarket|postmarket|fiidii

Env:
  TG_TOKEN        bot token (GitHub secret, never commit)
  CHANNEL         default @mrmultibagger
  ADMIN_CHAT_ID   Veer's private chat id with the bot (drafts go here)
  AUTO_POST       "true" posts straight to the channel, anything else = approval mode
  FORCE_RUN       "true" ignores weekend/holiday checks (manual tests)
  DRY_RUN         "true" prints the post and sends nothing
"""
import datetime as dt
import html
import json
import os
import random
import sys
import time
import xml.etree.ElementTree as ET

import requests

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
TOKEN = os.environ.get("TG_TOKEN", "")
CHANNEL = os.environ.get("CHANNEL", "@mrmultibagger")
ADMIN = os.environ.get("ADMIN_CHAT_ID", "")
AUTO = os.environ.get("AUTO_POST", "").lower() == "true"
FORCE = os.environ.get("FORCE_RUN", "").lower() == "true"
DRY = os.environ.get("DRY_RUN", "").lower() == "true"

# post time and last moment an approved draft may still go out (IST)
SLOTS = {
    "premarket": ((8, 30), (9, 10)),
    "postmarket": ((16, 0), (17, 0)),
    "fiidii": ((19, 30), (20, 30)),
}
FIIDII_DEADLINE = (20, 0)
# Minutes before a slot's post time that a run may legitimately start. A run
# that fires earlier than this (e.g. a badly delayed/early GitHub cron) exits
# at once instead of sleeping for hours and hitting the job timeout.
EARLY_GUARD_MIN = 30
# How long, in minutes, an approval-mode draft keeps its Approve button live,
# measured from when the draft is sent (not a fixed clock time).
APPROVAL_WINDOW_MIN = 45

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")


def now():
    return dt.datetime.now(IST)


def at(hm, base=None):
    base = base or now()
    return base.replace(hour=hm[0], minute=hm[1], second=0, microsecond=0)


def log(*a):
    print(now().strftime("%H:%M:%S"), *a, flush=True)


# ---------------------------------------------------------------- formatting

def inr(x, d=2):
    """Indian digit grouping: 1,23,456.78"""
    neg = x < 0
    s = f"{abs(x):.{d}f}"
    whole, _, frac = s.partition(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        parts = []
        while len(head) > 2:
            parts.insert(0, head[-2:])
            head = head[:-2]
        if head:
            parts.insert(0, head)
        whole = ",".join(parts + [tail])
    out = whole + ("." + frac if frac else "")
    return ("-" if neg else "") + out


def pct(x):
    return f"{'+' if x >= 0 else ''}{x:.2f}%"


def signed(x, d=2):
    return ("+" if x >= 0 else "-") + inr(abs(x), d)


def title_case(line):
    words = line.split(" ")
    out = []
    for w in words:
        i = 0
        while i < len(w) and not w[i].isalnum():
            i += 1
        if i < len(w) and w[i].isalpha() and not w.startswith(("#", "@", "http")):
            w = w[:i] + w[i].upper() + w[i + 1:]
        out.append(w)
    return " ".join(out)


def finish(lines):
    """House style: Title Case every word, one blank line between lines,
    no long dashes outside the title line."""
    clean = []
    for n, l in enumerate(x for x in lines if x and x.strip()):
        l = l.strip()
        if n > 0:
            l = l.replace("—", ",").replace("–", ",")
        clean.append(title_case(l))
    return "\n\n".join(clean)


def date_line(label):
    d = now()
    return f"{label} — {d.strftime('%A')}, {d.day} {d.strftime('%B %Y')}"


DISCLAIMER = "For Educational Purposes Only, Not Investment Advice."

SIGNOFFS = [
    "Patience Compounds, Just As Capital Does.",
    "A Composed Mind Is The Finest Position.",
    "Discipline First, Returns Follow In Their Own Time.",
    "Let The Market Speak, And Listen Well.",
    "Steady Hands, Clear Levels, Measured Risk.",
]

# The ONLY emojis allowed in any post (Veer's approved set, 2026-12-08):
# ❗😤💪🤝💸🧘🚀📈🧑‍💻🤌🤙🤯🥂🤵  -- do not use any emoji outside this set.
EMO = {
    "up": "📈",          # positive
    "strong_up": "🚀",   # strongly positive
    "cheers": "🥂",      # standout green day
    "down": "😤",        # negative / under pressure
    "strong_down": "🤯",  # sharply negative
    "mixed": "🧘",       # flat / mixed / stay composed
    "together": "🤝",    # both sides aligned
    "strength": "💪",    # conviction
    "money": "💸",       # flows
    "tech": "🧑‍💻",       # pre-market desk
    "persona": "🤵",     # Mr. Multibagger
    "close": "❗",       # closing line
}


def sentiment_emoji(p):
    if p >= 1.0:
        return EMO["strong_up"]
    if p > 0.05:
        return EMO["up"]
    if p <= -1.0:
        return EMO["strong_down"]
    if p < -0.05:
        return EMO["down"]
    return EMO["mixed"]

# Closing lines for the FII/DII post, rotated daily (no risk talk, never repeat
# the same one two days running).
FIIDII_CLOSERS = [
    "When Foreign And Domestic Money Walk In Together, The Market Takes Notice",
    "Follow The Flows, Then Trade Your Own Plan",
    "Smart Money Leaves Footprints, Read Them Well",
    "Liquidity Moves First, And Price Tends To Follow",
    "The Tape Tells A Story, Listen To Who Is Buying",
    "Numbers Rarely Shout, They Reward Those Who Read Them",
    "Every Flow Is A Clue, Patience Turns It Into Conviction",
    "Watch Where The Big Hands Go, Not Where The Noise Points",
    "Conviction Is Built Quietly, One Session At A Time",
    "The Market Rewards The Student Before The Gambler",
]


def ordinal(n):
    if 10 <= n % 100 <= 20:
        suf = "th"
    else:
        suf = {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suf}"


STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "state", "fiidii.json")


def _load_state():
    try:
        with open(STATE_FILE) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {"month": "", "mtd_fii": 0.0, "mtd_dii": 0.0,
                "last_date": "", "days": {}}


def _save_state(s):
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    with open(STATE_FILE, "w") as fh:
        json.dump(s, fh, indent=2, sort_keys=True)


# ---------------------------------------------------------------- data

class NSE:
    def __init__(self):
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": UA, "Accept": "*/*",
                               "Accept-Language": "en-US,en;q=0.9",
                               "Referer": "https://www.nseindia.com/"})
        self.ready = False

    def _warm(self):
        if not self.ready:
            for u in ("https://www.nseindia.com/",
                      "https://www.nseindia.com/market-data/live-equity-market"):
                try:
                    self.s.get(u, timeout=20)
                except requests.RequestException as e:
                    log("nse warm", e)
            self.ready = True

    def get(self, path, tries=3):
        self._warm()
        for i in range(tries):
            try:
                r = self.s.get("https://www.nseindia.com/api/" + path, timeout=25)
                if r.status_code == 200:
                    return r.json()
                log("nse", path, r.status_code)
            except (requests.RequestException, ValueError) as e:
                log("nse", path, e)
            self.ready = False
            self._warm()
            time.sleep(3 * (i + 1))
        return None


nse = NSE()


def yahoo(symbol, rng="5d", interval="1d"):
    """Return list of (date, open, high, low, close) and meta from Yahoo chart API."""
    for host in ("query1", "query2"):
        try:
            r = requests.get(
                f"https://{host}.finance.yahoo.com/v8/finance/chart/{symbol}",
                params={"range": rng, "interval": interval},
                headers={"User-Agent": UA}, timeout=20)
            if r.status_code != 200:
                continue
            res = r.json()["chart"]["result"][0]
            q = res["indicators"]["quote"][0]
            rows = []
            for t, o, h, l, c in zip(res["timestamp"], q["open"], q["high"],
                                     q["low"], q["close"]):
                if c is not None:
                    rows.append((dt.datetime.fromtimestamp(t, IST).date(), o, h, l, c))
            return rows, res.get("meta", {})
        except (requests.RequestException, KeyError, IndexError, TypeError, ValueError) as e:
            log("yahoo", symbol, e)
    return [], {}


def last_change(symbol):
    """(last, pct change vs previous close) from Yahoo, or None."""
    rows, meta = yahoo(symbol)
    if not rows:
        return None
    last = meta.get("regularMarketPrice") or rows[-1][4]
    prev = rows[-2][4] if len(rows) >= 2 else meta.get("chartPreviousClose")
    if not prev:
        return None
    return last, (last - prev) / prev * 100


def is_trading_day(d):
    if d.weekday() >= 5:
        return False
    data = nse.get("holiday-master?type=trading")
    if not data:
        log("holiday list unavailable, assuming trading day")
        return True
    for h in data.get("CM", []):
        try:
            if dt.datetime.strptime(h["tradingDate"], "%d-%b-%Y").date() == d:
                log("NSE holiday:", h.get("description"))
                return False
        except (KeyError, ValueError):
            pass
    return True


def _num(x):
    try:
        return float(str(x).replace(",", "").replace("%", "").strip())
    except (TypeError, ValueError):
        return None


def _scan_gift(obj):
    """Walk a JSON blob and pull the first last-price + percent-change pair."""
    stack = [obj]
    while stack:
        o = stack.pop()
        if isinstance(o, dict):
            keys = {k.lower(): k for k in o}
            last = next((keys[k] for k in ("lastprice", "last", "ltp") if k in keys), None)
            chg = next((keys[k] for k in ("perchange", "percentchange", "pchange",
                                          "pchg", "change_percent") if k in keys), None)
            if last and chg:
                lv, cv = _num(o[last]), _num(o[chg])
                if lv and cv is not None and 15000 < lv < 60000:
                    return lv, cv
            stack.extend(o.values())
        elif isinstance(o, list):
            stack.extend(o)
    return None


def gift_nifty():
    for path in ("NextApi/apiClient?functionName=getGiftNiftyData",
                 "NextApi/apiClient?functionName=getGiftNifty",
                 "liveEquity-derivatives?index=gift_nifty",
                 "giftnifty"):
        data = nse.get(path, tries=1)
        if data:
            hit = _scan_gift(data)
            if hit:
                return hit
    return None


def headlines(n=4):
    feeds = [
        "https://economictimes.indiatimes.com/markets/stocks/news/rssfeeds/2146842.cms",
        "https://www.business-standard.com/rss/markets-106.rss",
    ]
    for f in feeds:
        try:
            r = requests.get(f, headers={"User-Agent": UA}, timeout=20)
            root = ET.fromstring(r.content)
            items = [i.findtext("title", "").strip() for i in root.iter("item")]
            items = [i for i in items if i][:n]
            if items:
                return items
        except (requests.RequestException, ET.ParseError) as e:
            log("rss", f, e)
    return []


# ---------------------------------------------------------------- posts

# ---------------------------------------------------------------- posts helpers

NUM_WORDS = ["Zero", "One", "Two", "Three", "Four", "Five", "Six", "Seven",
             "Eight", "Nine", "Ten"]


def num_word(n):
    return NUM_WORDS[n] if 0 <= n <= 10 else str(n)


ORDINAL_WORDS = ["Zeroth", "First", "Second", "Third", "Fourth", "Fifth", "Sixth",
                 "Seventh", "Eighth", "Ninth", "Tenth"]


def ordinal_word(n):
    return ORDINAL_WORDS[n] if 0 <= n <= 10 else ordinal(n)


def art(word):
    return "An" if word[:1].upper() in "AEIO" or word[:2] == "Ei" else "A"


def pick_two(pool, d):
    i = d.timetuple().tm_yday % len(pool)
    j = (i + 1 + (d.day % (len(pool) - 1))) % len(pool)
    if j == i:
        j = (i + 1) % len(pool)
    return pool[i], pool[j]


def nifty_trend(rows):
    """(direction, streak) for the run ending at the latest close."""
    closes = [r[4] for r in rows]
    if len(closes) < 2:
        return None, 0
    up = closes[-1] >= closes[-2]
    n = 0
    for i in range(len(closes) - 1, 0, -1):
        if (closes[i] >= closes[i - 1]) == up:
            n += 1
        else:
            break
    return ("up" if up else "down"), n


def nifty_levels(c):
    base = int(c // 100 * 100)
    return {"s1": base, "s2": base - 100, "s3": base - 50,
            "r1": base + 200, "r2": base + 300}


def next_weekday_name(d):
    nxt = d + dt.timedelta(days=1)
    while nxt.weekday() >= 5:
        nxt += dt.timedelta(days=1)
    return nxt.strftime("%A")


def fetch_fiidii_latest():
    """Latest FII and DII cash net (cr), any date: (fii, dii, date) or None."""
    data = nse.get("fiidiiTradeReact")
    if not data:
        return None
    fii = dii = day = None
    for r in data:
        cat = r.get("category", "").upper()
        try:
            net = float(str(r["netValue"]).replace(",", ""))
            dd = dt.datetime.strptime(r["date"], "%d-%b-%Y").date()
        except (KeyError, ValueError):
            continue
        if "FII" in cat or "FPI" in cat:
            fii, day = net, dd
        elif "DII" in cat:
            dii, day = net, dd
    if fii is None or dii is None:
        return None
    return fii, dii, day


# Full names for the common large caps, for "Stocks In Focus". Unmapped
# symbols just show the symbol.
STOCK_NAMES = {
    "RELIANCE": "RELIANCE INDUSTRIES", "TCS": "TATA CONSULTANCY SERVICES",
    "HDFCBANK": "HDFC BANK", "ICICIBANK": "ICICI BANK", "INFY": "INFOSYS",
    "HINDUNILVR": "HINDUSTAN UNILEVER", "ITC": "ITC", "SBIN": "STATE BANK OF INDIA",
    "BHARTIARTL": "BHARTI AIRTEL", "KOTAKBANK": "KOTAK MAHINDRA BANK",
    "LT": "LARSEN & TOUBRO", "AXISBANK": "AXIS BANK", "HCLTECH": "HCL TECHNOLOGIES",
    "BAJFINANCE": "BAJAJ FINANCE", "MARUTI": "MARUTI SUZUKI", "ASIANPAINT": "ASIAN PAINTS",
    "SUNPHARMA": "SUN PHARMACEUTICAL", "TITAN": "TITAN COMPANY",
    "ULTRACEMCO": "ULTRATECH CEMENT", "WIPRO": "WIPRO", "NESTLEIND": "NESTLE INDIA",
    "ONGC": "OIL & NATURAL GAS CORP", "NTPC": "NTPC", "POWERGRID": "POWER GRID CORP",
    "TATAMOTORS": "TATA MOTORS", "TATASTEEL": "TATA STEEL", "JSWSTEEL": "JSW STEEL",
    "HINDALCO": "HINDALCO INDUSTRIES", "COALINDIA": "COAL INDIA",
    "BAJAJFINSV": "BAJAJ FINSERV", "TECHM": "TECH MAHINDRA",
    "ADANIENT": "ADANI ENTERPRISES", "ADANIPORTS": "ADANI PORTS",
    "GRASIM": "GRASIM INDUSTRIES", "CIPLA": "CIPLA", "DRREDDY": "DR REDDY'S LABORATORIES",
    "EICHERMOT": "EICHER MOTORS", "BRITANNIA": "BRITANNIA INDUSTRIES",
    "DIVISLAB": "DIVI'S LABORATORIES", "HEROMOTOCO": "HERO MOTOCORP",
    "BPCL": "BHARAT PETROLEUM", "SHRIRAMFIN": "SHRIRAM FINANCE",
    "APOLLOHOSP": "APOLLO HOSPITALS", "TATACONSUM": "TATA CONSUMER PRODUCTS",
    "BAJAJ-AUTO": "BAJAJ AUTO", "SBILIFE": "SBI LIFE INSURANCE",
    "HDFCLIFE": "HDFC LIFE INSURANCE", "INDUSINDBK": "INDUSIND BANK",
    "M&M": "MAHINDRA & MAHINDRA", "JIOFIN": "JIO FINANCIAL SERVICES", "TRENT": "TRENT",
}


def stock_label(sym):
    name = STOCK_NAMES.get(sym)
    return f"{name} ({sym})" if name else sym


PRE_CLOSERS = [
    "Let The Levels Guide Your Entries, Not The Opening Tick",
    "Plan The Trade First, Then Trade The Plan",
    "Patience In The First Hour Often Pays The Most",
    "Respect The Levels And Size Your Positions Well",
    "Let Price Confirm The Move Before You Commit",
    "Stay Nimble, The First Move Is Rarely The Final One",
    "Protect Your Capital Before You Chase The Returns",
    "Discipline At The Open Sets The Tone For The Day",
    "Trade What You See, Not What You Feel",
]

POST_CLOSERS = [
    "A Day Well Traded Is A Day Well Planned",
    "Review The Session, Then Rest The Mind",
    "Let The Winners Run And Keep The Losers Small",
    "Consistency Beats Intensity Over A Full Year",
    "The Close Is Done, Tomorrow Is A Fresh Setup",
    "Protect Your Capital, The Opportunities Keep Coming",
    "Journal Today, Sharpen Tomorrow",
    "Process Over Profit, Every Single Session",
]


def build_premarket():
    d = now()
    missing = []
    L = ["#MultibaggerMarketPulse #PreMarket",
         f"{EMO['tech']} Pre-Market Update, {ordinal(d.day)} {d.strftime('%B')} {d.year}"]

    rows, _ = yahoo("^NSEI", "20d")
    prev_c = rows[-1][4] if rows else None
    prev_wd = rows[-1][0].strftime("%A") if rows else "The Previous Session"
    direction, streak = nifty_trend(rows) if rows else (None, 0)

    g = gift_nifty()
    if g and prev_c:
        gap = g[0] - prev_c
        band = prev_c * 0.0015
        bias = "Positive" if gap > band else "Negative" if gap < -band else "Flat"
    elif g:
        bias = "Positive" if g[1] > 0.1 else "Negative" if g[1] < -0.1 else "Flat"
    else:
        bias = "Flat"
    start_word = {"Positive": "Positive", "Negative": "Soft", "Flat": "Flat"}[bias]
    head = f"Markets Look Set For A {start_word} Start"
    if direction and streak >= 2:
        head += f", After {num_word(streak)} Days Of {'Buying' if direction == 'up' else 'Selling'}"
    head_emo = sentiment_emoji(g[1]) if g else EMO["mixed"]
    L.append(f"{head} {head_emo}")

    L.append("GIFT Nifty,")
    if g and prev_c is not None:
        rel = "Above" if g[0] > prev_c else "Below" if g[0] < prev_c else "Near"
        opn = "Positive" if g[0] > prev_c else "Negative" if g[0] < prev_c else "Flat"
        L.append(f"Trading Around {inr(round(g[0]), 0)}, {rel} {prev_wd}'s Nifty Close, "
                 f"Pointing To A {opn} Opening.")
    else:
        missing.append("GIFT Nifty")

    L.append("Previous Close,")
    sx = last_change("^BSESN")
    if sx:
        L.append(f"Sensex Closed At {inr(sx[0])}, {'Up' if sx[1] >= 0 else 'Down'} {abs(sx[1]):.2f}%.")
    else:
        missing.append("Sensex close")
    if rows and len(rows) >= 2:
        c, p = rows[-1][4], rows[-2][4]
        ch = (c - p) / p * 100
        L.append(f"Nifty Closed At {inr(round(c), 0)}, {'Up' if ch >= 0 else 'Down'} {abs(ch):.2f}%.")
    else:
        missing.append("Nifty close")

    L.append("Global Cues,")
    dow, sp, nq = last_change("^DJI"), last_change("^GSPC"), last_change("^IXIC")
    if dow and sp and nq:
        vb = lambda x: "Rose" if x >= 0 else "Fell"
        L.append(f"On Wall Street, The Dow {vb(dow[1])} {abs(dow[1]):.2f}%, The S&P 500 "
                 f"{vb(sp[1])} {abs(sp[1]):.2f}%, And The Nasdaq {vb(nq[1])} {abs(nq[1]):.2f}%.")
    else:
        missing.append("Wall Street")
    asia = [("^N225", "Nikkei"), ("^HSI", "Hang Seng"), ("^KS11", "Kospi"),
            ("000001.SS", "Shanghai")]
    avs = [(nm, last_change(sym)) for sym, nm in asia]
    ups = [nm for nm, v in avs if v and v[1] >= 0]
    downs = [nm for nm, v in avs if v and v[1] < 0]
    if ups and not downs:
        L.append("Asian Markets Are Higher This Morning.")
    elif downs and not ups:
        L.append("Asian Markets Are Lower This Morning.")
    elif len(ups) > len(downs) and len(downs) == 1:
        L.append(f"Asian Markets Are Mostly Higher This Morning, With {downs[0]} The Exception.")
    elif len(downs) > len(ups) and len(ups) == 1:
        L.append(f"Asian Markets Are Mostly Lower This Morning, With {ups[0]} The Exception.")
    elif len(ups) > len(downs):
        L.append("Asian Markets Are Mostly Higher This Morning.")
    elif len(downs) > len(ups):
        L.append("Asian Markets Are Mostly Lower This Morning.")
    elif ups or downs:
        L.append("Asian Markets Are Mixed This Morning.")
    br = last_change("BZ=F")
    if br:
        L.append(f"Brent Crude Is Around ${br[0]:.0f} Per Barrel.")

    L.append("Institutional Flows,")
    fl = fetch_fiidii_latest()
    if fl:
        fii, dii, fd = fl
        L.append(f"FIIs Net {'Bought' if fii >= 0 else 'Sold'} ₹{inr(round(abs(fii)), 0)} Cr "
                 f"On {fd.strftime('%A')}, And DIIs Net {'Bought' if dii >= 0 else 'Sold'} "
                 f"₹{inr(round(abs(dii)), 0)} Cr.")
    else:
        missing.append("FII/DII flows")

    L.append("Key Levels To Watch,")
    if prev_c:
        lv = nifty_levels(prev_c)
        L.append(f"Support, Around {inr(lv['s1'], 0)}, Then {inr(lv['s2'], 0)} To {inr(lv['s3'], 0)}.")
        L.append(f"Resistance, Around {inr(lv['r1'], 0)}, Then {inr(lv['r2'], 0)}.")
    else:
        missing.append("levels")

    c1, c2 = pick_two(PRE_CLOSERS, d)
    L.append(f"{c1} {EMO['strength']}")
    L.append(f"{c2} {EMO['close']}")
    return finish(L), missing


SECTORS = ["NIFTY BANK", "NIFTY IT", "NIFTY AUTO", "NIFTY PHARMA", "NIFTY FMCG",
           "NIFTY METAL", "NIFTY REALTY", "NIFTY ENERGY", "NIFTY MEDIA",
           "NIFTY PSU BANK", "NIFTY FIN SERVICE", "NIFTY CONSUMER DURABLES",
           "NIFTY OIL & GAS", "NIFTY HEALTHCARE INDEX"]
SECTOR_NAMES = {"NIFTY FIN SERVICE": "Financials", "NIFTY HEALTHCARE INDEX": "Healthcare",
                "NIFTY CONSUMER DURABLES": "Consumer Durables", "NIFTY PSU BANK": "PSU Bank",
                "NIFTY OIL & GAS": "Oil & Gas", "NIFTY IT": "IT", "NIFTY FMCG": "FMCG",
                "NIFTY METAL": "Metals"}


def sec_name(s):
    return SECTOR_NAMES.get(s, s.replace("NIFTY ", "").title())


def _movers(kind):
    """kind: 'gainers' or 'loosers'. Returns [(symbol, pChange), ...] from the
    Nifty 50 bucket of NSE live-analysis-variations, sorted by magnitude."""
    data = nse.get("live-analysis-variations?index=" + kind)
    if not data:
        return []
    bucket = None
    for key in ("NIFTY", "FOSec", "allSec", "SECGTR20", "SECLWR20"):
        b = data.get(key)
        if isinstance(b, dict) and isinstance(b.get("data"), list) and b["data"]:
            bucket = b["data"]
            break
    if bucket is None:
        for v in data.values():
            if isinstance(v, dict) and isinstance(v.get("data"), list) and v["data"]:
                bucket = v["data"]
                break
    if not bucket:
        return []
    out = []
    for r in bucket:
        if not isinstance(r, dict):
            continue
        sym = r.get("symbol") or r.get("symbol_name")
        pv = _num(r.get("perChange", r.get("pChange", r.get("netPrice"))))
        if sym and pv is not None:
            out.append((sym, pv))
    out.sort(key=lambda x: x[1], reverse=(kind == "gainers"))
    return out


# kept for backward compatibility
def _top_movers(kind):
    return _movers(kind)


def build_postmarket():
    d = now()
    missing = []
    idx = {}
    data = nse.get("allIndices")
    if data:
        for row in data.get("data", []):
            idx[row.get("index")] = row

    nifty = idx.get("NIFTY 50")
    rows, _ = yahoo("^NSEI", "20d")
    direction, streak = nifty_trend(rows) if rows else (None, 0)
    nf_up = (nifty["percentChange"] >= 0) if nifty else (direction == "up")

    secs = [(sec_name(s), idx[s]["percentChange"]) for s in SECTORS if s in idx]
    secs.sort(key=lambda x: x[1], reverse=True)
    vix = idx.get("INDIA VIX")

    # headline
    rng = None
    if nifty and nifty.get("high") and nifty.get("low") and nifty.get("previousClose"):
        rng = (nifty["high"] - nifty["low"]) / nifty["previousClose"] * 100
    session = "Volatile" if (rng and rng > 1.1) else (
        "Rangebound" if nifty and abs(nifty["percentChange"]) < 0.25 else "Steady")
    lead = ""
    if secs:
        lead = f", Led By {secs[0][0]} And {secs[1][0]}" if nf_up else \
               f", Dragged By {secs[-1][0]} And {secs[-2][0]}"
    held = "But Buyers Held On" if nf_up else "And Sellers Stayed In Control"
    pm_emo = sentiment_emoji(nifty["percentChange"]) if nifty else (
        EMO["up"] if nf_up else EMO["down"])
    L = ["#MultibaggerMarketPulse #PostMarket",
         f"{EMO['up']} Post-Market Recap, {ordinal(d.day)} {d.strftime('%B')} {d.year}",
         f"A {session} Session, {held}{lead} {pm_emo}"]

    # index closes with points
    if nifty:
        L.append(f"Sensex Closed At {{sx}}, {{sxd}}.")  # placeholder replaced below
    sx = last_change("^BSESN")
    sx_rows, _ = yahoo("^BSESN", "10d")
    if sx and sx_rows and len(sx_rows) >= 2:
        pts = sx_rows[-1][4] - sx_rows[-2][4]
        L[-1] = (f"Sensex Closed At {inr(sx[0])}, {'Up' if pts >= 0 else 'Down'} "
                 f"{inr(abs(pts))} Points Or {abs(sx[1]):.2f}%.")
    elif sx:
        L[-1] = f"Sensex Closed At {inr(sx[0])}, {'Up' if sx[1] >= 0 else 'Down'} {abs(sx[1]):.2f}%."
    else:
        L.pop() if L[-1].startswith("Sensex Closed At {") else None
        missing.append("Sensex close")
    if nifty:
        L.append(f"Nifty Closed At {inr(nifty['last'])}, {'Up' if nifty['variation'] >= 0 else 'Down'} "
                 f"{inr(abs(nifty['variation']))} Points Or {abs(nifty['percentChange']):.2f}%.")
    else:
        missing.append("Nifty close")

    # streak narrative
    if direction == "up" and streak >= 2:
        ow = ordinal_word(streak)
        L.append(f"Both Indices Extended Gains To {art(ow)} {ow} Straight Session.")
    elif direction == "down" and streak >= 2:
        ow = ordinal_word(streak)
        L.append(f"Both Indices Extended Losses To {art(ow)} {ow} Straight Session.")
    elif nf_up:
        L.append("Both Indices Closed Higher, Recovering From The Previous Session.")
    else:
        L.append("Both Indices Closed Lower After A Soft Session.")

    # what moved the market (data-driven)
    L.append("What Moved The Market,")
    if secs:
        if nf_up:
            L.append(f"Gains Were Led By {secs[0][0]} And {secs[1][0]}, While "
                     f"{secs[-1][0]} And {secs[-2][0]} Lagged.")
        else:
            L.append(f"Losses Were Led By {secs[-1][0]} And {secs[-2][0]}, While "
                     f"{secs[0][0]} And {secs[1][0]} Held Up.")
    flt = fetch_fiidii_latest()
    if flt:
        fii, dii, _ = flt
        L.append(f"Institutional Flows Stayed In Focus, With FIIs Net "
                 f"{'Buying' if fii >= 0 else 'Selling'} And DIIs Net "
                 f"{'Buying' if dii >= 0 else 'Selling'} In The Cash Market.")

    # sector lines
    if secs:
        up_secs = [s for s in secs if s[1] > 0]
        dn_secs = [s for s in secs if s[1] < 0]
        if len(up_secs) >= 3:
            L.append(f"{up_secs[0][0]} Led The Sectors, Up {abs(up_secs[0][1]):.2f}%, With "
                     f"{up_secs[1][0]} Up {abs(up_secs[1][1]):.2f}% And {up_secs[2][0]} Also Higher.")
        elif up_secs:
            L.append(f"{up_secs[0][0]} Led The Sectors, Up {abs(up_secs[0][1]):.2f}%.")
        if len(dn_secs) >= 3:
            L.append(f"{dn_secs[-1][0]}, {dn_secs[-2][0]} And {dn_secs[-3][0]} Ended Lower.")
        elif dn_secs:
            L.append(f"{', '.join(s[0] for s in dn_secs)} Ended Lower.")
    else:
        missing.append("Sector moves")

    # stocks in focus
    g, lo = _movers("gainers"), _movers("loosers")
    if g:
        L.append("Stocks In Focus,")
        L.append(", ".join(stock_label(s) for s, _ in g[:4]) + " Were Among The Top Gainers.")
        if lo:
            L.append(", ".join(stock_label(s) for s, _ in lo[:4]) + " Were Among The Laggards.")
    else:
        missing.append("Top gainers/losers")

    # broader market
    mid = idx.get("NIFTY MIDCAP 100") or idx.get("NIFTY MIDCAP 50")
    small = idx.get("NIFTY SMLCAP 100") or idx.get("NIFTY SMALLCAP 100")
    if mid and small:
        L.append("Broader Market,")
        mp, spc = mid["percentChange"], small["percentChange"]
        if mp >= 0 and spc >= 0:
            better = "Smallcaps" if spc >= mp else "Midcaps"
            L.append(f"Midcaps And Smallcaps Both Ended Higher, With {better} Doing Better.")
        elif mp < 0 and spc < 0:
            L.append("Midcaps And Smallcaps Both Ended Lower.")
        else:
            L.append(f"Midcaps {'Rose' if mp >= 0 else 'Fell'} While Smallcaps "
                     f"{'Rose' if spc >= 0 else 'Fell'}.")

    # advance / decline among Nifty 50
    adv = len([x for x in g if x[1] > 0])
    decl = len([x for x in lo if x[1] < 0])
    if adv + decl >= 30:
        if nf_up:
            L.append(f"Among Nifty 50 Stocks, {adv} Advanced And {decl} Declined.")
        else:
            L.append(f"Among Nifty 50 Stocks, {decl} Declined And {adv} Advanced.")

    # levels
    if nifty:
        lv = nifty_levels(nifty["last"])
        L.append(f"Levels To Watch For {next_weekday_name(d)},")
        L.append(f"Support, Around {inr(lv['s1'], 0)}, Then {inr(lv['s2'], 0)}.")
        L.append(f"Resistance, Around {inr(lv['r1'], 0)}, Then {inr(lv['r2'], 0)}.")

    c1, c2 = pick_two(POST_CLOSERS, d)
    L.append(f"{c1} {EMO['strength']}")
    L.append(f"{c2} {EMO['close']}")
    return finish(L), missing


def fetch_fiidii():
    data = nse.get("fiidiiTradeReact")
    if not data:
        return None
    out, day = {}, None
    for r in data:
        cat = r.get("category", "").upper()
        key = "FII" if "FII" in cat or "FPI" in cat else "DII" if "DII" in cat else None
        if key:
            out[key] = float(str(r["netValue"]).replace(",", ""))
            out[key + "_buy"] = float(str(r["buyValue"]).replace(",", ""))
            out[key + "_sell"] = float(str(r["sellValue"]).replace(",", ""))
            day = dt.datetime.strptime(r["date"], "%d-%b-%Y").date()
    if day != now().date() or "FII" not in out or "DII" not in out:
        log("fii/dii not yet updated, latest:", day)
        return None
    return out


def _flow_clause(today_net, prior_nets, month_name):
    """One short, always-accurate clause about today's flow, from month history.
    prior_nets is this month's earlier daily nets, oldest to newest."""
    buying = today_net >= 0
    same_dir = [n for n in prior_nets if (n >= 0) == buying]
    if prior_nets and (not same_dir or abs(today_net) >= max(abs(n) for n in same_dir)):
        return (f"Their Biggest Single-Day Buying Of {month_name} So Far" if buying
                else f"Their Heaviest Single-Day Selling Of {month_name} So Far")
    if prior_nets:
        if (prior_nets[-1] >= 0) != buying:
            return ("Returning To The Buy Side After Selling" if buying
                    else "Reversing To The Sell Side After Buying")
        return "Staying On The Buy Side" if buying else "Staying On The Sell Side"
    return ""


def build_fiidii(f, persist=True):
    fii, dii = f["FII"], f["DII"]
    combined = fii + dii
    d = now()
    month = d.strftime("%B")

    # Month-to-date, carried in a committed state file (seeded once from the
    # last known cumulative). Idempotent per date, so re-runs never double-count.
    s = _load_state()
    ym = d.strftime("%Y-%m")
    tdate = d.date().isoformat()
    same_month = s.get("month") == ym
    prior_days = s.get("days", {}) if same_month else {}
    prior_fii = [prior_days[k]["fii"] for k in sorted(prior_days)]
    prior_dii = [prior_days[k]["dii"] for k in sorted(prior_days)]
    already = same_month and s.get("last_date", "") >= tdate
    if not same_month:
        mtd_fii, mtd_dii = fii, dii
    elif already:
        mtd_fii, mtd_dii = s.get("mtd_fii", 0.0), s.get("mtd_dii", 0.0)
    else:
        mtd_fii = s.get("mtd_fii", 0.0) + fii
        mtd_dii = s.get("mtd_dii", 0.0) + dii
    if persist and not already:
        days = dict(prior_days)
        days[tdate] = {"fii": fii, "dii": dii}
        _save_state({"month": ym, "mtd_fii": mtd_fii, "mtd_dii": mtd_dii,
                     "last_date": tdate, "days": days})

    if fii >= 0 and dii >= 0:
        head = f"Both FIIs And DIIs Were Net Buyers Today {EMO['together']}"
    elif fii < 0 and dii < 0:
        head = f"Both FIIs And DIIs Were Net Sellers Today {EMO['down']}"
    elif fii < 0 <= dii:
        head = f"FIIs Sold While DIIs Stepped In Today {EMO['strength']}"
    else:
        head = f"FIIs Bought While DIIs Booked Profits Today {EMO['mixed']}"

    def line(name, net, prior):
        verb = "Bought" if net >= 0 else "Sold"
        clause = _flow_clause(net, prior, month)
        tail = f", {clause}" if clause else ""
        return f"{name} Net {verb} \u20b9{inr(round(abs(net)), 0)} Cr{tail}."

    def mtd_line(label, v):
        return f"{label} Net, {'+' if v >= 0 else '-'}\u20b9{inr(round(abs(v)), 0)} Cr."

    stance = "Buyers" if combined >= 0 else "Sellers"
    closer = FIIDII_CLOSERS[d.timetuple().tm_yday % len(FIIDII_CLOSERS)]

    L = [
        "#MultibaggerMarketPulse #FIIDIIData",
        f"{EMO['money']} FII DII Data, {ordinal(d.day)} {month} {d.year}",
        head,
        line("FIIs", fii, prior_fii),
        line("DIIs", dii, prior_dii),
        f"Combined, Institutions Were Net {stance} Of About \u20b9{inr(round(abs(combined)), 0)} Cr.",
        f"{month} So Far,",
        mtd_line("FII", mtd_fii),
        mtd_line("DII", mtd_dii),
        f"{closer} {EMO['close']}",
    ]
    return finish(L)


# ---------------------------------------------------------------- telegram

def tg(method, **params):
    if DRY:
        log("DRY", method, json.dumps(params)[:300])
        return {"message_id": 0}
    for i in range(4):
        try:
            r = requests.post(f"https://api.telegram.org/bot{TOKEN}/{method}",
                              json=params, timeout=40)
            j = r.json()
            if j.get("ok"):
                return j["result"]
            log("tg error", method, j.get("description"))
            if r.status_code == 429:
                time.sleep(j.get("parameters", {}).get("retry_after", 5))
                continue
            if r.status_code < 500:
                return None
        except (requests.RequestException, ValueError) as e:
            log("tg", method, type(e).__name__)
        time.sleep(3 * (i + 1))
    return None


def wait_until(t):
    s = (t - now()).total_seconds()
    if s > 0:
        log("waiting", int(s), "s until", t.strftime("%H:%M"))
        time.sleep(s)


def bold_html(text):
    """Return the post with the whole body bold for Telegram, leaving the
    first line (the hashtags) in normal font. Sent with parse_mode=HTML, so
    &, < and > in the text are escaped first. Veer's standing rule, 2026-12-20.
    """
    esc = html.escape(text, quote=False)  # escapes & < > only
    head, sep, body = esc.partition("\n\n")  # first line = hashtags
    if sep:
        return head + sep + "<b>" + body + "</b>"
    return "<b>" + esc + "</b>"


def publish(text, slot):
    # Timing is owned by the scheduler that dispatches this run at the right
    # moment, so post straight away. We only hold back the last few minutes if
    # we started slightly before the post time, never hours (which would risk
    # the job timeout).
    target = at(SLOTS[slot][0])
    gap = (target - now()).total_seconds()
    if 0 < gap <= EARLY_GUARD_MIN * 60:
        wait_until(target)
    res = tg("sendMessage", chat_id=CHANNEL, text=bold_html(text),
             parse_mode="HTML", disable_web_page_preview=True)
    log("posted" if res else "POST FAILED")
    if ADMIN:
        tg("sendMessage", chat_id=ADMIN,
           text=("Posted To The Channel." if res else "Posting Failed, Please Check."))
    return bool(res)


def approval_flow(text, slot, missing):
    """Send draft to Veer; post on Approve, drop on Skip, replace on reply."""
    if not ADMIN:
        log("ADMIN_CHAT_ID missing, cannot ask for approval")
        return False
    # drain old updates so stale button presses are ignored
    ups = tg("getUpdates", offset=-1, timeout=0) or []
    offset = ups[-1]["update_id"] + 1 if ups else 0

    post_at = at(SLOTS[slot][0])
    # Keep the Approve button live for a generous window from right now, so a
    # late-started run still gives Veer real time to approve (a fixed clock
    # cutoff could leave only a minute or two).
    cutoff = now() + dt.timedelta(minutes=APPROVAL_WINDOW_MIN)
    note = f"Draft For {post_at.strftime('%I:%M %p')} IST. Approve To Post"
    if missing:
        note += f". Could Not Fetch: {', '.join(missing)}"
    note += ". Reply To This Message With Edited Text To Replace It."
    kb = {"inline_keyboard": [[{"text": "Approve", "callback_data": "ok"},
                               {"text": "Skip", "callback_data": "skip"}]]}
    msg = tg("sendMessage", chat_id=ADMIN, text=bold_html(text), reply_markup=kb,
             parse_mode="HTML", disable_web_page_preview=True)
    tg("sendMessage", chat_id=ADMIN, text=note)
    if not msg:
        return False
    draft_id = msg["message_id"]

    while now() < cutoff:
        ups = tg("getUpdates", offset=offset, timeout=50,
                 allowed_updates=["message", "callback_query"]) or []
        for u in ups:
            offset = u["update_id"] + 1
            cq = u.get("callback_query")
            if cq and str(cq["from"]["id"]) == str(ADMIN) and \
                    cq.get("message", {}).get("message_id") == draft_id:
                tg("answerCallbackQuery", callback_query_id=cq["id"])
                tg("editMessageReplyMarkup", chat_id=ADMIN, message_id=draft_id,
                   reply_markup={"inline_keyboard": []})
                if cq["data"] == "skip":
                    tg("sendMessage", chat_id=ADMIN, text="Skipped, Nothing Was Posted.")
                    return False
                tg("sendMessage", chat_id=ADMIN, text="Approved. It Will Go Out On Time.")
                return publish(text, slot)
            m = u.get("message")
            if m and str(m["chat"]["id"]) == str(ADMIN) and m.get("text") and \
                    m.get("reply_to_message", {}).get("message_id") == draft_id:
                text = m["text"]
                tg("editMessageReplyMarkup", chat_id=ADMIN, message_id=draft_id,
                   reply_markup={"inline_keyboard": []})
                new = tg("sendMessage", chat_id=ADMIN, text=bold_html(text),
                         reply_markup=kb, parse_mode="HTML",
                         disable_web_page_preview=True)
                if new:
                    draft_id = new["message_id"]
                    cutoff = now() + dt.timedelta(minutes=APPROVAL_WINDOW_MIN)
                    tg("sendMessage", chat_id=ADMIN, text="Edited Draft Above, Approve To Post.")
    tg("editMessageReplyMarkup", chat_id=ADMIN, message_id=draft_id,
       reply_markup={"inline_keyboard": []})
    tg("sendMessage", chat_id=ADMIN, text="No Approval In Time, This Post Was Not Sent.")
    return False


def main():
    slot = sys.argv[1] if len(sys.argv) > 1 else ""
    if slot not in SLOTS:
        sys.exit("usage: bot.py premarket|postmarket|fiidii")
    today = now().date()
    if not FORCE and not is_trading_day(today):
        log("not a trading day, exiting")
        return

    # Guard against a run that fires far too early (a mistimed cron/dispatch):
    # bail out at once rather than sleeping/polling for hours and tripping the
    # job timeout. fiidii is allowed to start from its own earliest window.
    target = at(SLOTS[slot][0])
    earliest = target - dt.timedelta(minutes=EARLY_GUARD_MIN)
    if not FORCE and now() < earliest:
        log("too early for", slot, "- exiting; expected around",
            target.strftime("%H:%M"))
        return

    if slot == "premarket":
        text, missing = build_premarket()
    elif slot == "postmarket":
        settle = at((15, 40))  # let closing data settle
        if 0 < (settle - now()).total_seconds() <= EARLY_GUARD_MIN * 60:
            wait_until(settle)
        text, missing = build_postmarket()
    else:
        f = None
        while True:
            f = fetch_fiidii()
            if f or now() >= at(FIIDII_DEADLINE):
                break
            time.sleep(180)
        if not f:
            log("FII/DII data not published by 8 PM")
            if ADMIN:
                tg("sendMessage", chat_id=ADMIN,
                   text="FII/DII Data Was Not Published By NSE By 8:00 PM, So Nothing Was Posted.")
            return
        text, missing = build_fiidii(f, persist=not DRY), []
        # data arriving late: post as soon as it is ready instead of at 7:30
        if now() > at(SLOTS[slot][0]):
            SLOTS[slot] = ((now().hour, now().minute), SLOTS[slot][1])

    print("-" * 40 + "\n" + text + "\n" + "-" * 40, flush=True)
    if DRY:
        return
    if AUTO:
        publish(text, slot)
    else:
        approval_flow(text, slot, missing)


if __name__ == "__main__":
    main()
