#!/usr/bin/env python3
"""
Deriv gold bot: FVG retrace + engulfing candle, M5, Multipliers with TP/SL.
Runs in Termux:  pip install websockets
Uses the NEW Deriv API (api.derivws.com). You need:
  1. A PAT token (starts with pat_) with the Trade scope.
  2. An App ID from developers.deriv.com (register an app of type PAT).
     Old/legacy App IDs (like 1089) do not work.
Start on DEMO first.

Run:
  export DERIV_TOKEN=your_token
  export DERIV_APP_ID=your_app_id
  python deriv_gold_bot.py
"""
import asyncio, json, os, re, subprocess, sys, urllib.request
from datetime import datetime, timedelta, timezone
import websockets

# ---------------- SETTINGS ----------------
def _read(env, path):
    """Value from the environment, else from a file in the home folder."""
    v = os.environ.get(env, "")
    if not v:
        try:
            with open(os.path.expanduser(path)) as f:
                v = f.read()
        except OSError:
            v = ""
    return "".join(v.split())          # drops spaces / line breaks from pasting


def clean_token(v):
    """Pull a clean pat_ token out of whatever was pasted (survives double pastes)."""
    m = re.search(r"pat_[0-9a-fA-F]{64}", v)
    return m.group(0) if m else v


TOKEN       = clean_token(_read("DERIV_TOKEN", "~/.deriv_token"))
APP_ID      = _read("DERIV_APP_ID", "~/.deriv_app_id")
ACCOUNT_TYPE = "demo"          # change to "real" only after good demo results
SYMBOL      = "frxXAUUSD"      # check it is offered on your account
GRANULARITY = 300              # M5 only
STAKE       = 2.0              # USD per trade (must be >= SL_USD)
MULTIPLIER  = 500              # must be a value Deriv allows for gold
SL_USD      = 2.0              # MAX loss per trade (USD) - never above 2
TP_USD      = 5.0              # MIN profit per trade (USD) - never below 5
USE_FVG     = True             # FVG retrace + engulfing setup
USE_FVG_M15 = True             # FVGs found on M15, M5 engulfing entry inside the zone
FVG15_AGE   = 16               # M15 FVG valid for this many M15 candles (16 = 4 hours)
USE_SWEEP_M15 = True           # liquidity sweep on M15, M5 break of structure entry
SWEEP15_AGE = 4                # M15 sweep valid for this many M15 candles (4 = 1 hour)
USE_ENGULF_M5  = True          # 5m engulfing candle, in the direction of the M15 BOS
USE_ENGULF_M15 = True          # 15m engulfing candle, entered on the next 5m candles
ENGULF15_AGE   = 2             # enter within this many M5 candles after the M15 engulfing closes
ENGULF_STRONG  = True          # engulfing body must be at least the average of the last 10 bodies
# --- SMC extras ---
USE_OB_M5   = True             # order block on M5 (retrace into OB, M5 rejection candle)
USE_OB_M15  = True             # order block on M15, M5 rejection entry
OB_IMPULSE  = 1.8              # impulse body must be this many x the average body
OB_AGE      = 30               # M5 OB valid for this many M5 candles
OB15_AGE    = 12               # M15 OB valid for this many M15 candles
USE_EQ_SWEEP = True            # equal highs/lows (EQH/EQL) liquidity sweep on M5
EQ_TOL_PCT  = 0.0004           # two swings within 0.04% of price count as "equal"
USE_CHOCH   = True             # M5 change of character / market structure shift
USE_PD_FILTER = True           # BUY only in discount, SELL only in premium (M15 range)
PD_LOOKBACK = 48               # M15 candles that define the dealing range (48 = 12 hours)
USE_SWEEP   = True             # liquidity sweep setup (M5) + BOS (M15)
USE_CRT     = True             # CRT: 1H range candle swept, M5 entry
CRT_MAX_AGE = 2                # CRT valid for this many hours after the 1H sweep candle closes
CRT_MSS_LOOKBACK = 6           # M5 close must break the last N M5 highs/lows
SWING_N     = 2                # candles each side to confirm a swing point
SWEEP_LOOKBACK = 40            # M5 candles to look back for liquidity
BOS_MAX_AGE = 16               # M15 BOS must be within this many M15 candles
# --- Auto-adjust (trailing) once a trade is in profit ---
TRAIL_START    = 3.0           # start locking profit once trade is +$3
TRAIL_GIVEBACK = 1.5           # lock = highest profit - $1.5 (sell if price falls back to it)
TP_NEAR_PCT    = 0.8           # when profit reaches 80% of the TP ...
TP_EXTEND      = 2.0           # ... move the TP up by $2
TP_MAX         = 20.0          # never extend the TP beyond this
ZONE_AGE    = 30               # FVG stays valid for this many candles
MAX_TRADES_PER_DAY = 6         # all sessions together
MAX_LOSSES_PER_DAY = 2         # stop for the day after this many losing trades
DAILY_LOSS_LIMIT   = 4.0       # also stop if the day's loss reaches this (USD)
COOLDOWN_CANDLES   = 6         # wait after a loss (6 x 5m = 30 min)

# --- Trading sessions (the bot ONLY trades inside these) ---
# 10 AM Nairobi (EAT = UTC+3, no daylight saving)
SESSION_EAT = ((10, 0), (12, 0))        # 10:00 - 12:00 EAT
# US open, in New York time (daylight saving handled automatically)
SESSION_US  = ((9, 30), (12, 0))        # 09:30 - 12:00 New York

# --- US news filter (USD high-impact events from the Forex Factory weekly feed) ---
NEWS_FILTER     = True
NEWS_BEFORE_MIN = 30           # no new trades this many minutes before a news release
NEWS_AFTER_MIN  = 30           # ... and this many minutes after
NEWS_IMPACT     = ("High",)    # add "Medium" to avoid more events
NEWS_FAILSAFE   = True         # if the feed can't be loaded, avoid the usual US release times
MANUAL_NEWS_UTC = []           # extra blackout times, e.g. ["2026-12-23 13:30"]
NEWS_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
# ------------------------------------------
SL_USD = min(SL_USD, 2.0)      # hard caps
TP_USD = max(TP_USD, 5.0)
STAKE  = max(STAKE, SL_USD)    # Deriv needs stake >= stop loss


API = "https://api.derivws.com"


class AuthError(Exception):
    pass


def reload_credentials():
    global TOKEN, APP_ID
    TOKEN = clean_token(_read("DERIV_TOKEN", "~/.deriv_token"))
    APP_ID = _read("DERIV_APP_ID", "~/.deriv_app_id")


def rest(method, path):
    req = urllib.request.Request(API + path, method=method, headers={
        "Authorization": f"Bearer {TOKEN}",
        "Deriv-App-ID": APP_ID,
        "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        body = e.read().decode()[:300]
        if e.code == 401:
            raise AuthError(f"HTTP 401 {body}")
        sys.exit(f"REST {path} failed: HTTP {e.code} {body}")


def pick_account():
    res = rest("GET", "/trading/v1/options/accounts")
    data = res.get("data", res)
    if isinstance(data, dict):
        data = data.get("accounts", [data])
    for acc in data:
        blob = json.dumps(acc).lower()
        if ACCOUNT_TYPE in blob:
            return acc
    sys.exit("No %s account found. Response was: %s" % (ACCOUNT_TYPE, json.dumps(res)[:400]))


STATE_FILE = os.path.expanduser("~/.gold_bot_state.json")


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(day, trades, pnl, losses, locked, cooldown):
    try:
        with open(STATE_FILE, "w") as f:
            json.dump({"day": str(day), "trades": trades, "pnl": pnl,
                       "losses": losses, "locked": locked, "cooldown": cooldown}, f)
    except OSError:
        pass


def notify(msg):
    print(datetime.now().strftime("%H:%M:%S"), msg, flush=True)
    try:  # needs the Termux:API app + `pkg install termux-api`
        subprocess.run(["termux-notification", "--title", "Gold bot",
                        "--content", msg], timeout=5)
    except Exception:
        pass


def us_is_dst(u):
    """US daylight saving: 2nd Sunday of March 07:00 UTC -> 1st Sunday of Nov 06:00 UTC."""
    def nth_sunday(year, month, n):
        d = datetime(year, month, 1, tzinfo=timezone.utc)
        d += timedelta(days=(6 - d.weekday()) % 7)
        return d + timedelta(weeks=n - 1)
    start = nth_sunday(u.year, 3, 2).replace(hour=7)
    end = nth_sunday(u.year, 11, 1).replace(hour=6)
    return start <= u < end


def in_kill_zone():
    """True only during 10:00-12:00 EAT or the US open (New York time)."""
    return session_name() is not None


def session_name(u=None):
    u = u or datetime.now(timezone.utc)
    if u.weekday() >= 5:                       # Sat/Sun
        return None
    eat = u + timedelta(hours=3)
    t = eat.hour * 60 + eat.minute
    (h1, m1), (h2, m2) = SESSION_EAT
    if h1 * 60 + m1 <= t < h2 * 60 + m2:
        return "10AM EAT"
    ny = u + timedelta(hours=-4 if us_is_dst(u) else -5)
    t = ny.hour * 60 + ny.minute
    (h1, m1), (h2, m2) = SESSION_US
    if h1 * 60 + m1 <= t < h2 * 60 + m2:
        return "US open"
    return None


NEWS = {"events": None, "fetched": 0.0}      # events: list of (utc datetime, title)
NEWS_CACHE = os.path.expanduser("~/.gold_bot_news.json")


def refresh_news():
    """Load USD high-impact events (cache file, refreshed every 3 hours)."""
    import time
    if time.time() - NEWS["fetched"] < 3 * 3600:
        return
    raw = None
    try:
        with urllib.request.urlopen(urllib.request.Request(
                NEWS_URL, headers={"User-Agent": "Mozilla/5.0"}), timeout=20) as r:
            raw = json.loads(r.read().decode())
        with open(NEWS_CACHE, "w") as f:
            json.dump({"t": time.time(), "data": raw}, f)
    except Exception as e:
        print("News feed error:", e, flush=True)
        try:
            with open(NEWS_CACHE) as f:
                cached = json.load(f)
            if time.time() - cached["t"] < 8 * 86400:
                raw = cached["data"]
        except Exception:
            pass
    NEWS["fetched"] = time.time()
    if raw is None:
        NEWS["events"] = None
        return
    ev = []
    for e in raw:
        try:
            cur = e.get("country") or e.get("currency")
            if cur == "USD" and e.get("impact") in NEWS_IMPACT:
                d = datetime.fromisoformat(e["date"]).astimezone(timezone.utc)
                ev.append((d, e.get("title", "news")))
        except Exception:
            continue
    NEWS["events"] = ev
    print(f"News loaded: {len(ev)} USD events this week", flush=True)


def news_blocked(u=None):
    """Returns a reason string if trading should pause for news, else None."""
    if not NEWS_FILTER:
        return None
    u = u or datetime.now(timezone.utc)
    before, after = timedelta(minutes=NEWS_BEFORE_MIN), timedelta(minutes=NEWS_AFTER_MIN)
    for t in MANUAL_NEWS_UTC:
        d = datetime.strptime(t, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
        if d - before <= u <= d + after:
            return f"manual news {t}"
    ev = NEWS["events"]
    if ev is not None:
        for d, title in ev:
            if d - before <= u <= d + after:
                return f"{title} at {d:%H:%M} UTC"
        return None
    if NEWS_FAILSAFE and u.weekday() < 5:        # feed down: avoid usual US release times
        ny = u + timedelta(hours=-4 if us_is_dst(u) else -5)
        t = ny.hour * 60 + ny.minute
        for h, m in ((8, 30), (10, 0), (14, 0)):
            if abs(t - (h * 60 + m)) <= max(NEWS_BEFORE_MIN, NEWS_AFTER_MIN):
                return f"news feed down, avoiding {h:02d}:{m:02d} New York"
    return None


def swings(c, n=SWING_N):
    """Confirmed swing highs/lows as lists of (index, price).
    Strictly beyond the n candles on the left, equal-or-beyond on the right."""
    hi, lo = [], []
    for i in range(n, len(c) - n):
        left = range(i - n, i)
        right = range(i + 1, i + n + 1)
        if all(c[i]["high"] > c[j]["high"] for j in left) and \
           all(c[i]["high"] >= c[j]["high"] for j in right):
            hi.append((i, c[i]["high"]))
        if all(c[i]["low"] < c[j]["low"] for j in left) and \
           all(c[i]["low"] <= c[j]["low"] for j in right):
            lo.append((i, c[i]["low"]))
    return hi, lo


def m15_bias(c15):
    """BOS on M15: a close beyond the last swing point. Returns 'BULL','BEAR' or None."""
    hi, lo = swings(c15)
    bias, last_i = None, -1
    broken_hi, broken_lo = set(), set()
    for i in range(len(c15)):
        # most recent swing confirmed before candle i
        sh = [p for p in hi if p[0] + SWING_N < i and p[0] not in broken_hi]
        sl = [p for p in lo if p[0] + SWING_N < i and p[0] not in broken_lo]
        if sh and c15[i]["close"] > sh[-1][1]:
            bias, last_i = "BULL", i
            broken_hi.add(sh[-1][0])
        elif sl and c15[i]["close"] < sl[-1][1]:
            bias, last_i = "BEAR", i
            broken_lo.add(sl[-1][0])
    if bias and len(c15) - 1 - last_i <= BOS_MAX_AGE:
        return bias
    return None


def sweep_signal(c5, bias):
    """Liquidity sweep on M5 in the direction of the M15 BOS."""
    if bias is None:
        return None
    win = c5[-SWEEP_LOOKBACK:]
    cur = win[-1]
    hi, lo = swings(win[:-1])
    if bias == "BULL" and lo:
        lvl = min(p[1] for p in lo[-3:])                 # sell-side liquidity
        if cur["low"] < lvl and cur["close"] > lvl and cur["close"] > cur["open"]:
            return "BUY"
    if bias == "BEAR" and hi:
        lvl = max(p[1] for p in hi[-3:])                 # buy-side liquidity
        if cur["high"] > lvl and cur["close"] < lvl and cur["close"] < cur["open"]:
            return "SELL"
    return None


def ob_signal(c, trig=None, age=OB_AGE):
    """Order block: last opposite candle before an impulse that breaks the
    previous 10-candle high/low. Entry on the first retrace into the block
    with a rejection candle. c = zone candles, trig = M5 trigger candles."""
    same = trig is None
    trig = c if same else trig
    n = len(c)
    if n < 14 or len(trig) < 3:
        return None
    cur, prev = trig[-1], trig[-2]
    bodies = [abs(x["close"] - x["open"]) for x in c]
    last_i = n - 3 if same else n - 1
    for i in range(last_i, max(11, n - age) - 1, -1):          # newest impulse first
        avg = sum(bodies[i - 10:i]) / 10
        imp, win = c[i], c[i - 10:i]
        if avg <= 0 or bodies[i] < OB_IMPULSE * avg:
            continue
        after = c[i + 1:]
        if imp["close"] > imp["open"] and imp["close"] > max(x["high"] for x in win):
            for j in range(i - 1, max(i - 6, 0), -1):
                if c[j]["close"] < c[j]["open"]:                   # bullish OB
                    lo, hi = c[j]["low"], c[j]["high"]
                    if any(x["close"] < lo for x in after):
                        break
                    if cur["low"] <= hi and prev["low"] > hi and \
                       cur["close"] > cur["open"] and cur["close"] > lo:
                        return "BUY"
                    break
        elif imp["close"] < imp["open"] and imp["close"] < min(x["low"] for x in win):
            for j in range(i - 1, max(i - 6, 0), -1):
                if c[j]["close"] > c[j]["open"]:                   # bearish OB
                    lo, hi = c[j]["low"], c[j]["high"]
                    if any(x["close"] > hi for x in after):
                        break
                    if cur["high"] >= lo and prev["high"] < lo and \
                       cur["close"] < cur["open"] and cur["close"] < hi:
                        return "SELL"
                    break
    return None


def eq_signal(c5):
    """Sweep of equal highs / equal lows (resting liquidity) on M5."""
    if len(c5) < 30:
        return None
    win, cur = c5[-60:-1], c5[-1]
    hi, lo = swings(win)
    tol = cur["close"] * EQ_TOL_PCT
    lows, highs = lo[-6:], hi[-6:]
    for x in range(len(lows)):
        for y in range(x + 1, len(lows)):
            if abs(lows[x][1] - lows[y][1]) <= tol:
                lvl = min(lows[x][1], lows[y][1])
                if cur["low"] < lvl and cur["close"] > lvl and cur["close"] > cur["open"]:
                    return "BUY"
    for x in range(len(highs)):
        for y in range(x + 1, len(highs)):
            if abs(highs[x][1] - highs[y][1]) <= tol:
                lvl = max(highs[x][1], highs[y][1])
                if cur["high"] > lvl and cur["close"] < lvl and cur["close"] < cur["open"]:
                    return "SELL"
    return None


def choch_signal(c5):
    """Change of character / MSS on M5. After lower highs and lower lows
    (sell-side liquidity taken), a close above the last lower high = BUY.
    Mirror for SELL. Only fires on the candle that makes the break."""
    if len(c5) < 30:
        return None
    win = c5[-60:]
    hi, lo = swings(win)
    if len(hi) < 2 or len(lo) < 2:
        return None
    cur, prev = win[-1], win[-2]
    if hi[-2][1] > hi[-1][1] and lo[-2][1] > lo[-1][1]:               # bearish structure
        lvl = hi[-1][1]
        if cur["close"] > lvl >= prev["close"] and cur["close"] > cur["open"]:
            return "BUY"
    if hi[-2][1] < hi[-1][1] and lo[-2][1] < lo[-1][1]:               # bullish structure
        lvl = lo[-1][1]
        if cur["close"] < lvl <= prev["close"] and cur["close"] < cur["open"]:
            return "SELL"
    return None


def pd_ok(sig, c15, price):
    """Premium/discount: BUY only below the 50% of the M15 range, SELL only above."""
    if not USE_PD_FILTER or not c15:
        return True
    rng = c15[-PD_LOOKBACK:]
    top, bot = max(x["high"] for x in rng), min(x["low"] for x in rng)
    mid = (top + bot) / 2
    return price < mid if sig == "BUY" else price > mid


def engulf_dir(prev, cur):
    """'BUY' for a bullish engulfing candle, 'SELL' for bearish, else None."""
    if prev["close"] < prev["open"] and cur["close"] > cur["open"] and \
       cur["close"] > prev["open"] and cur["open"] < prev["close"]:
        return "BUY"
    if prev["close"] > prev["open"] and cur["close"] < cur["open"] and \
       cur["close"] < prev["open"] and cur["open"] > prev["close"]:
        return "SELL"
    return None


def strong_body(c):
    """Last candle's body is at least the average body of the 10 before it."""
    if not ENGULF_STRONG or len(c) < 12:
        return True
    avg = sum(abs(x["close"] - x["open"]) for x in c[-11:-1]) / 10
    return abs(c[-1]["close"] - c[-1]["open"]) >= avg


def engulf_m5_signal(c5, bias):
    """Engulfing on M5, only in the direction of the M15 BOS."""
    if bias is None or len(c5) < 12:
        return None
    d = engulf_dir(c5[-2], c5[-1])
    if d and strong_body(c5) and \
       ((d == "BUY" and bias == "BULL") or (d == "SELL" and bias == "BEAR")):
        return d
    return None


def engulf_m15_signal(c5, c15):
    """Engulfing on M15; enter on M5 within the first candles after it closes."""
    if len(c15) < 12 or len(c5) < 2:
        return None
    last = c15[-1]
    d = engulf_dir(c15[-2], last)
    if not d or not strong_body(c15):
        return None
    cur = c5[-1]
    age = cur["epoch"] - (last["epoch"] + 900)          # seconds since M15 close
    if age < 0 or age > ENGULF15_AGE * GRANULARITY:
        return None
    after = [x for x in c5 if x["epoch"] >= last["epoch"] + 900]
    if d == "BUY" and cur["close"] > cur["open"] and \
       not any(x["close"] < last["low"] for x in after):
        return "BUY"
    if d == "SELL" and cur["close"] < cur["open"] and \
       not any(x["close"] > last["high"] for x in after):
        return "SELL"
    return None


def sweep15_signal(c5, c15):
    """Liquidity sweep on M15 (price takes a swing high/low and closes back
    inside), then entry on M5 when it breaks the last M5 highs/lows."""
    if len(c15) < 12 or len(c5) < CRT_MSS_LOOKBACK + 2:
        return None
    hi, lo = swings(c15)
    cur, prior = c5[-1], c5[-1 - CRT_MSS_LOOKBACK:-1]
    n = len(c15)
    for j in range(n - 1, max(n - 1 - SWEEP15_AGE, SWING_N + 1), -1):   # newest first
        sw = c15[j]
        after = [x for x in c5 if x["epoch"] >= sw["epoch"] + 900]
        lows = [p for p in lo if p[0] + SWING_N < j and j - p[0] <= 40]
        highs = [p for p in hi if p[0] + SWING_N < j and j - p[0] <= 40]
        if lows:
            lvl = min(p[1] for p in lows[-3:])
            if sw["low"] < lvl < sw["close"] and \
               not any(x["close"] < sw["low"] for x in after) and \
               cur["close"] > cur["open"] and \
               cur["close"] > max(x["high"] for x in prior):
                return "BUY"
        if highs:
            lvl = max(p[1] for p in highs[-3:])
            if sw["high"] > lvl > sw["close"] and \
               not any(x["close"] > sw["high"] for x in after) and \
               cur["close"] < cur["open"] and \
               cur["close"] < min(x["low"] for x in prior):
                return "SELL"
    return None


def crt_signal(c5, h1):
    """Candle Range Theory. h1 = closed 1H candles, c5 = closed M5 candles.
    C1 = range candle, C2 = candle that sweeps one side of C1 and closes back
    inside it. Entry on M5 once price breaks structure back toward the range."""
    if len(h1) < 2 or len(c5) < CRT_MSS_LOOKBACK + 2:
        return None
    c1, c2 = h1[-2], h1[-1]
    c2_close_time = c2["epoch"] + 3600
    now = c5[-1]["epoch"] + GRANULARITY
    if now - c2_close_time > CRT_MAX_AGE * 3600:
        return None
    mid = (c1["high"] + c1["low"]) / 2
    after = [x for x in c5 if x["epoch"] >= c2_close_time]
    cur, prior = c5[-1], c5[-1 - CRT_MSS_LOOKBACK:-1]
    if c2["low"] < c1["low"] and c2["high"] <= c1["high"] and \
       c1["low"] < c2["close"] <= c1["high"]:                      # bullish CRT
        if any(x["close"] < c2["low"] for x in after):
            return None                                           # invalidated
        if cur["close"] > cur["open"] and cur["close"] < mid and \
           cur["close"] > max(x["high"] for x in prior):
            return "BUY"
    if c2["high"] > c1["high"] and c2["low"] >= c1["low"] and \
       c1["low"] <= c2["close"] < c1["high"]:                      # bearish CRT
        if any(x["close"] > c2["high"] for x in after):
            return None
        if cur["close"] < cur["open"] and cur["close"] > mid and \
           cur["close"] < min(x["low"] for x in prior):
            return "SELL"
    return None


def find_signal(c, trig=None, age=ZONE_AGE):
    """FVG retrace + engulfing.
    c    = candles used to find FVG zones (oldest first, closed only)
    trig = candles for the engulfing trigger and zone touch (default: same as c)
    Returns 'BUY', 'SELL' or None."""
    same = trig is None
    trig = c if same else trig
    n = len(c)
    cur, prev = trig[-1], trig[-2]
    bull_engulf = (prev["close"] < prev["open"] and cur["close"] > cur["open"]
                   and cur["close"] > prev["open"] and cur["open"] < prev["close"])
    bear_engulf = (prev["close"] > prev["open"] and cur["close"] < cur["open"]
                   and cur["close"] < prev["open"] and cur["open"] > prev["close"])
    if not (bull_engulf or bear_engulf):
        return None
    last_k = n - 3 if same else n - 2          # higher-TF zones may use the newest candle
    for k in range(max(0, n - age), last_k):
        a, b = c[k], c[k + 2]
        after = c[k + 3:]
        if bull_engulf and a["high"] < b["low"]:          # bullish FVG
            lo, hi = a["high"], b["low"]
            if all(x["close"] > lo for x in after) and \
               min(prev["low"], cur["low"]) <= hi and cur["close"] > lo:
                return "BUY"
        if bear_engulf and a["low"] > b["high"]:          # bearish FVG
            lo, hi = b["high"], a["low"]
            if all(x["close"] < hi for x in after) and \
               max(prev["high"], cur["high"]) >= lo and cur["close"] < hi:
                return "SELL"
    return None


async def main():
    if not TOKEN or not APP_ID:
        sys.exit("No token/App ID. Put the token in ~/.deriv_token and the App ID "
                 "in ~/.deriv_app_id (or export DERIV_TOKEN and DERIV_APP_ID).")
    acc = pick_account()
    acc_id = acc.get("account_id") or acc.get("id") or acc.get("loginid")
    currency = acc.get("currency", "USD")
    otp = rest("POST", f"/trading/v1/options/accounts/{acc_id}/otp")
    url = otp["data"]["url"]
    async with websockets.connect(url, ping_interval=20) as ws:
        async def send(req, want):
            await ws.send(json.dumps(req))
            while True:
                m = json.loads(await ws.recv())
                if "error" in m:
                    return m
                if m.get("msg_type") == want:
                    return m

        bal = await send({"balance": 1}, "balance")
        if "error" in bal:
            sys.exit(f"Connection error: {bal['error']['message']}")
        notify(f"Connected {acc_id} balance {bal['balance']['balance']} {currency}")
        a = {"currency": currency}

        st = load_state()
        today0 = datetime.now(timezone.utc).date()
        if st.get("day") == str(today0):          # restart on the same day: keep the limits
            day, trades, pnl = today0, st.get("trades", 0), st.get("pnl", 0.0)
            locked, cooldown, losses = st.get("locked", False), st.get("cooldown", 0), st.get("losses", 0)
            notify(f"Restored today: {trades} trades, {losses} losses"
                   + (", locked" if locked else ""))
        else:
            day, trades, pnl, locked, cooldown, losses = None, 0, 0.0, False, 0, 0
        last_epoch = None

        while True:
            today = datetime.now(timezone.utc).date()
            if today != day:
                day, trades, pnl, locked, cooldown, losses = today, 0, 0.0, False, 0, 0
                notify("New day: counters reset")
                save_state(day, trades, pnl, losses, locked, cooldown)

            r = await send({"ticks_history": SYMBOL, "style": "candles",
                            "granularity": GRANULARITY, "count": 100,
                            "end": "latest"}, "candles")
            if "error" in r:
                print("Data error:", r["error"]["message"])
                await asyncio.sleep(30)
                continue

            closed = r["candles"][:-1]               # drop forming candle
            if closed[-1]["epoch"] != last_epoch:
                last_epoch = closed[-1]["epoch"]
                if cooldown > 0:
                    cooldown -= 1
                ok = (not locked and cooldown == 0 and trades < MAX_TRADES_PER_DAY
                      and in_kill_zone())
                if ok and NEWS_FILTER:
                    await asyncio.to_thread(refresh_news)
                    why = news_blocked()
                    if why:
                        ok = False
                        print(f"Paused for news: {why}", flush=True)
                sig = None
                if ok:
                    c15, h1 = None, None
                    if USE_FVG_M15 or USE_SWEEP or USE_SWEEP_M15 or USE_ENGULF_M5 \
                            or USE_ENGULF_M15 or USE_OB_M15 or USE_PD_FILTER:
                        r15 = await send({"ticks_history": SYMBOL, "style": "candles",
                                          "granularity": 900, "count": 120,
                                          "end": "latest"}, "candles")
                        if "error" not in r15:
                            c15 = r15["candles"][:-1]
                    if USE_CRT:
                        rh = await send({"ticks_history": SYMBOL, "style": "candles",
                                         "granularity": 3600, "count": 6,
                                         "end": "latest"}, "candles")
                        if "error" not in rh:
                            h1 = rh["candles"][:-1]
                    bias = m15_bias(c15) if c15 else None
                    setups = []
                    if USE_FVG:
                        setups.append(("FVG M5", lambda: find_signal(closed)))
                    if USE_FVG_M15 and c15:
                        setups.append(("FVG M15", lambda: find_signal(c15, trig=closed, age=FVG15_AGE)))
                    if USE_OB_M5:
                        setups.append(("Order block M5", lambda: ob_signal(closed)))
                    if USE_OB_M15 and c15:
                        setups.append(("Order block M15", lambda: ob_signal(c15, trig=closed, age=OB15_AGE)))
                    if USE_SWEEP and c15:
                        setups.append(("Sweep M5 + BOS", lambda: sweep_signal(closed, bias)))
                    if USE_SWEEP_M15 and c15:
                        setups.append(("Sweep M15", lambda: sweep15_signal(closed, c15)))
                    if USE_EQ_SWEEP:
                        setups.append(("EQH/EQL sweep", lambda: eq_signal(closed)))
                    if USE_CHOCH:
                        setups.append(("CHoCH M5", lambda: choch_signal(closed)))
                    if USE_CRT and h1:
                        setups.append(("CRT", lambda: crt_signal(closed, h1)))
                    if USE_ENGULF_M15 and c15:
                        setups.append(("Engulfing M15", lambda: engulf_m15_signal(closed, c15)))
                    if USE_ENGULF_M5 and c15:
                        setups.append(("Engulfing M5", lambda: engulf_m5_signal(closed, bias)))
                    for name, fn in setups:
                        cand = fn()
                        if not cand:
                            continue
                        if pd_ok(cand, c15, closed[-1]["close"]):
                            sig = cand
                            notify(f"{name}: {sig}")
                            break
                        print(f"{name} {cand} skipped (premium/discount)", flush=True)
                if sig:
                    ctype = "MULTUP" if sig == "BUY" else "MULTDOWN"
                    buy = await send({"buy": 1, "price": STAKE, "parameters": {
                        "amount": STAKE, "basis": "stake", "contract_type": ctype,
                        "currency": a["currency"], "underlying_symbol": SYMBOL,
                        "multiplier": MULTIPLIER,
                        "limit_order": {"stop_loss": SL_USD,
                                        "take_profit": round(TP_USD, 2)}}}, "buy")
                    if "error" in buy:
                        notify(f"Trade rejected: {buy['error']['message']}")
                    else:
                        trades += 1
                        save_state(day, trades, pnl, losses, locked, cooldown)
                        cid = buy["buy"]["contract_id"]
                        notify(f"{sig} opened #{cid} ({trades}/{MAX_TRADES_PER_DAY}, {session_name()})")
                        # wait until the contract closes
                        await ws.send(json.dumps({"proposal_open_contract": 1,
                                                  "contract_id": cid, "subscribe": 1}))
                        cur_tp, lock, sell_sent = TP_USD, None, False
                        while True:
                            m = json.loads(await ws.recv())
                            poc = m.get("proposal_open_contract")
                            if m.get("msg_type") == "contract_update" and "error" in m:
                                print("TP update refused:", m["error"]["message"])
                            if poc and not poc.get("is_sold") and "profit" in poc:
                                pr = float(poc["profit"])
                                # 1) profit lock (trailing): sell if profit falls to the lock
                                if pr >= TRAIL_START:
                                    new_lock = pr - TRAIL_GIVEBACK
                                    if lock is None or new_lock > lock:
                                        lock = new_lock
                                        print(f"Profit lock now +{lock:.2f}", flush=True)
                                if lock is not None and pr <= lock and not sell_sent:
                                    sell_sent = True
                                    notify(f"Locking profit +{pr:.2f} (trail hit)")
                                    await ws.send(json.dumps({"sell": cid, "price": 0}))
                                # 2) move TP up when price is close to it
                                elif pr >= cur_tp * TP_NEAR_PCT and cur_tp < TP_MAX \
                                        and not sell_sent:
                                    cur_tp = min(cur_tp + TP_EXTEND, TP_MAX)
                                    notify(f"Near TP: moving TP to ${cur_tp:.2f}")
                                    await ws.send(json.dumps({
                                        "contract_update": 1, "contract_id": cid,
                                        "limit_order": {"take_profit": cur_tp}}))
                            if poc and poc.get("is_sold"):
                                p = float(poc["profit"])
                                pnl += p
                                notify(f"Closed #{cid}: {p:+.2f} USD (day {pnl:+.2f})")
                                if p < 0:
                                    cooldown = COOLDOWN_CANDLES
                                    losses += 1
                                    if losses >= MAX_LOSSES_PER_DAY:
                                        locked = True
                                        notify(f"{losses} losses today: done for today")
                                if pnl <= -DAILY_LOSS_LIMIT:
                                    locked = True
                                    notify("Daily loss limit hit: done for today")
                                save_state(day, trades, pnl, losses, locked, cooldown)
                                break
                        await ws.send(json.dumps({"forget_all": "proposal_open_contract"}))
            await asyncio.sleep(15)


def setup():
    """python deriv_gold_bot.py --setup : saves token + App ID, then tests them."""
    global TOKEN, APP_ID
    print("Paste your Deriv TOKEN once (long-press, Paste), then press Enter:")
    t = clean_token("".join(input().split()))
    if not t.startswith("pat_"):
        sys.exit("That does not look like a pat_ token. Run --setup again.")
    print("Paste your APP ID once, then press Enter:")
    a = "".join(input().split())
    m = re.search(r"[0-9a-fA-F]{8}-[0-9a-fA-F-]{20,}", a)
    a = m.group(0) if m else a
    for name, val in (("~/.deriv_token", t), ("~/.deriv_app_id", a)):
        p = os.path.expanduser(name)
        with open(p, "w") as f:
            f.write(val)
        os.chmod(p, 0o600)
    TOKEN, APP_ID = t, a
    print(f"Saved. Token length {len(t)}, App ID {a[:8]}... Testing with Deriv...")
    try:
        acc = pick_account()
        print("SUCCESS - token works. Account:",
              acc.get("account_id") or acc.get("id") or acc.get("loginid"))
    except AuthError as e:
        print("Deriv rejected it:", e)
        print("The token must be a PAT made under THIS App ID, with the trade scope.")
    except SystemExit as e:
        print(e)


async def runner():
    """Keeps the bot alive: waits for a fresh token or reconnects after a drop."""
    while True:
        try:
            await main()
        except AuthError as e:
            notify("Deriv rejected the token. Put a fresh one in ~/.deriv_token "
                   "(retrying every 5 min).")
            print("Detail:", e)
            print("The token must be a PAT created for THIS App ID, with the trade scope.",
                  flush=True)
            await asyncio.sleep(300)
            reload_credentials()
        except (websockets.exceptions.WebSocketException, OSError,
                asyncio.TimeoutError) as e:
            print("Connection problem:", e, "- reconnecting in 30s", flush=True)
            await asyncio.sleep(30)
            reload_credentials()


if __name__ == "__main__":
    if "--setup" in sys.argv:
        setup()
    else:
        asyncio.run(runner())
