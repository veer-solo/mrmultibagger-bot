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

# FII/DII post emojis. Swap these for the set Veer sends (5-6 emojis); the post
# uses: title, headline when both buy, when both sell, when mixed, closing line.
EMO = {
    "title": "\U0001F4CA",   # 📊
    "up": "\U0001F4C8",      # 📈
    "down": "\U0001F4C9",    # 📉
    "mixed": "⚖️",  # ⚖️
    "close": "❗",       # ❗
}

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

def build_premarket():
    L = [date_line("Pre-Market Brief"), ""]
    missing = []
    g = gift_nifty()
    if g:
        L.append(f"GIFT Nifty Stands At {inr(g[0])} ({pct(g[1])}).")
    else:
        missing.append("GIFT Nifty")

    us = [("^GSPC", "S&P 500"), ("^IXIC", "Nasdaq"), ("^DJI", "Dow Jones")]
    asia = [("^N225", "Nikkei"), ("^HSI", "Hang Seng"), ("^KS11", "Kospi")]
    for label, group in (("Wall Street Overnight", us), ("Asia This Morning", asia)):
        parts = []
        for sym, name in group:
            v = last_change(sym)
            if v:
                parts.append(f"{name} {pct(v[1])}")
        if parts:
            L.append(f"{label}: {', '.join(parts)}.")
        else:
            missing.append(label)

    other = []
    for sym, name, d in (("BZ=F", "Brent Crude $", 2), ("INR=X", "USD/INR ", 2),
                         ("GC=F", "Gold $", 0)):
        v = last_change(sym)
        if v:
            other.append(f"{name}{inr(v[0], d)} ({pct(v[1])})")
    if other:
        L.append("Commodities And Currency: " + ", ".join(other) + ".")

    rows, _ = yahoo("^NSEI", "10d")
    if rows:
        _, _, h, l, c = rows[-1]
        p = (h + l + c) / 3
        r1, s1 = 2 * p - l, 2 * p - h
        r2, s2 = p + (h - l), p - (h - l)
        L.append(f"Nifty Closed Previously At {inr(c)}.")
        L.append(f"Key Levels For Nifty: Support {inr(round(s1 / 5) * 5, 0)} And "
                 f"{inr(round(s2 / 5) * 5, 0)}, Resistance {inr(round(r1 / 5) * 5, 0)} "
                 f"And {inr(round(r2 / 5) * 5, 0)}.")
    else:
        missing.append("Nifty key levels")

    news = headlines()
    if news:
        L.append("Stocks And Themes In Focus:")
        L += [f"• {h.rstrip('.')}." for h in news]
    else:
        missing.append("Stocks in news")

    L += [random.choice(SIGNOFFS), DISCLAIMER, "#MultibaggerPreMarket"]
    return finish(L), missing


SECTORS = ["NIFTY BANK", "NIFTY IT", "NIFTY AUTO", "NIFTY PHARMA", "NIFTY FMCG",
           "NIFTY METAL", "NIFTY REALTY", "NIFTY ENERGY", "NIFTY MEDIA",
           "NIFTY PSU BANK", "NIFTY FIN SERVICE", "NIFTY CONSUMER DURABLES",
           "NIFTY OIL & GAS", "NIFTY HEALTHCARE INDEX"]
SECTOR_NAMES = {"NIFTY FIN SERVICE": "Financials", "NIFTY HEALTHCARE INDEX": "Healthcare",
                "NIFTY CONSUMER DURABLES": "Consumer Durables", "NIFTY PSU BANK": "PSU Bank",
                "NIFTY OIL & GAS": "Oil & Gas", "NIFTY IT": "IT", "NIFTY FMCG": "FMCG"}


def _top_movers(kind):
    """kind: 'gainers' or 'loosers'. Returns [(symbol, pChange), ...] sorted by
    magnitude, pulled from NSE's live-analysis-variations across all securities."""
    data = nse.get("live-analysis-variations?index=" + kind)
    if not data:
        return []
    # prefer the all-securities bucket, else any bucket with a data list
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
        p = r.get("perChange", r.get("pChange", r.get("netPrice")))
        pv = _num(p)
        if sym and pv is not None:
            out.append((sym, pv))
    out.sort(key=lambda x: x[1], reverse=(kind == "gainers"))
    return out


def build_postmarket():
    L = [date_line("Market Close"), ""]
    missing = []
    idx = {}
    data = nse.get("allIndices")
    if data:
        for d in data.get("data", []):
            idx[d.get("index")] = d
    nifty = idx.get("NIFTY 50")
    if nifty:
        L.append(f"Nifty 50 Closed At {inr(nifty['last'])}, {signed(nifty['variation'])} "
                 f"Points ({pct(nifty['percentChange'])}).")
    else:
        v = last_change("^NSEI")
        if v:
            L.append(f"Nifty 50 Closed At {inr(v[0])} ({pct(v[1])}).")
        else:
            missing.append("Nifty close")
    v = last_change("^BSESN")
    if v:
        L.append(f"Sensex Closed At {inr(v[0])} ({pct(v[1])}).")
    else:
        missing.append("Sensex close")
    bank = idx.get("NIFTY BANK")
    if bank:
        L.append(f"Bank Nifty Settled At {inr(bank['last'])} ({pct(bank['percentChange'])}).")
    vix = idx.get("INDIA VIX")
    if vix:
        L.append(f"India VIX At {inr(vix['last'])} ({pct(vix['percentChange'])}).")

    g = _top_movers("gainers")
    lo = _top_movers("loosers")  # NSE spells it this way
    if g:
        L.append("Top Gainers: " + ", ".join(f"{s} {pct(c)}" for s, c in g[:3]) + ".")
    if lo:
        L.append("Top Losers: " + ", ".join(f"{s} {pct(c)}" for s, c in lo[:3]) + ".")
    if not g and not lo:
        # fall back to Nifty 50 constituents
        stocks = nse.get("equity-stockIndices?index=NIFTY 50")
        if stocks and stocks.get("data"):
            rows = [s for s in stocks["data"] if s.get("symbol") != "NIFTY 50"]
            rows.sort(key=lambda s: s.get("pChange", 0), reverse=True)
            L.append("Top Gainers: " + ", ".join(
                f"{s['symbol']} {pct(s['pChange'])}" for s in rows[:3]) + ".")
            L.append("Top Losers: " + ", ".join(
                f"{s['symbol']} {pct(s['pChange'])}" for s in rows[-3:][::-1]) + ".")
        else:
            missing.append("Top gainers/losers")

    secs = [(SECTOR_NAMES.get(s, s.replace("NIFTY ", "").title()), idx[s]["percentChange"])
            for s in SECTORS if s in idx]
    if secs:
        secs.sort(key=lambda x: x[1], reverse=True)
        L.append("Sector Leaders: " + ", ".join(f"{n} {pct(c)}" for n, c in secs[:3]) + ".")
        L.append("Sector Laggards: " + ", ".join(f"{n} {pct(c)}" for n, c in secs[-3:][::-1]) + ".")
    else:
        missing.append("Sector moves")

    L += [random.choice(SIGNOFFS), DISCLAIMER, "#MultibaggerPostMarket"]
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
        head = f"Both FIIs And DIIs Were Net Buyers Today {EMO['up']}"
    elif fii < 0 and dii < 0:
        head = f"Both FIIs And DIIs Were Net Sellers Today {EMO['down']}"
    elif fii < 0 <= dii:
        head = f"FIIs Sold While DIIs Stepped In Today {EMO['mixed']}"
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
        f"{EMO['title']} FII DII Data, {ordinal(d.day)} {month} {d.year}",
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


def publish(text, slot):
    wait_until(at(SLOTS[slot][0]))
    res = tg("sendMessage", chat_id=CHANNEL, text=text, disable_web_page_preview=True)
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

    post_at, cutoff = at(SLOTS[slot][0]), at(SLOTS[slot][1])
    note = f"Draft For {post_at.strftime('%I:%M %p')} IST. Approve To Post"
    if missing:
        note += f". Could Not Fetch: {', '.join(missing)}"
    note += ". Reply To This Message With Edited Text To Replace It."
    kb = {"inline_keyboard": [[{"text": "Approve", "callback_data": "ok"},
                               {"text": "Skip", "callback_data": "skip"}]]}
    msg = tg("sendMessage", chat_id=ADMIN, text=text, reply_markup=kb,
             disable_web_page_preview=True)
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
                new = tg("sendMessage", chat_id=ADMIN, text=text, reply_markup=kb,
                         disable_web_page_preview=True)
                if new:
                    draft_id = new["message_id"]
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

    if slot == "premarket":
        text, missing = build_premarket()
    elif slot == "postmarket":
        wait_until(at((15, 40)))  # let closing data settle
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
