"""Gold bot: Telegram updates, analysis and signals. No automatic trading.

Needs: pip install requests pypdf
Set TELEGRAM_TOKEN and TELEGRAM_CHAT_ID, then run: python goldbot.py
"""
import hmac, html, io, json, os, re, sqlite3, threading, time, traceback
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
import requests

TOKEN = os.environ["TELEGRAM_TOKEN"]
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]
LOCAL = timezone(timedelta(hours=3))  # Addis Ababa time
DAILY_HOUR = 8                        # daily report time
MOVE_ALERT = 0.5                      # alert on this % price move
STATE_FILE = "state.json"
ICON = {1: "\U0001F7E2", -1: "\U0001F534", 0: "\u26aa"}
HEADERS = {"User-Agent": "Mozilla/5.0"}


def get(url):
    r = requests.get(url, headers=HEADERS, timeout=30)
    r.raise_for_status()
    return r


def price():
    return float(get("https://api.gold-api.com/price/XAU").json()["price"])


def news(limit=5):
    url = ("https://news.google.com/rss/search?q=gold+price+OR+XAUUSD+OR+"
           "Federal+Reserve+when:1d&hl=en-US&gl=US&ceid=US:en")
    items = ET.fromstring(get(url).content).findall(".//item")
    return [(i.findtext("title"), i.findtext("link")) for i in items[:limit]]


def fred(series):
    """Latest value and the change from the one before."""
    # no browser User-Agent here; only ask for recent data
    start = (datetime.now(LOCAL) - timedelta(days=60)).date()
    r = requests.get("https://fred.stlouisfed.org/graph/fredgraph.csv",
                     params={"id": series, "cosd": start}, timeout=60)
    r.raise_for_status()
    text = r.text
    values = []
    for line in text.strip().splitlines()[1:]:
        try:
            values.append(float(line.split(",")[1]))
        except ValueError:
            pass  # holidays have no value
    return values[-1], values[-1] - values[-2]


def direction(p, last_price):
    """Simple score: each factor votes +1 (up), -1 (down) or 0."""
    score, used, lines = 0, 0, []
    if p and last_price:
        change = (p - last_price) / last_price * 100
        vote = 1 if change > 0.3 else -1 if change < -0.3 else 0
        score, used = score + vote, used + 1
        lines.append(f"{ICON[vote]} Price since last report: {change:+.2f}%")
    for name, series in [("Real yield (10Y)", "DFII10"), ("US dollar index", "DTWEXBGS")]:
        try:
            value, change = fred(series)
        except Exception as error:
            print(f"analysis failed: {series}: {type(error).__name__}: {error}")
            lines.append(f"\u26aa {name}: unavailable")
            continue
        vote = -1 if change > 0 else 1 if change < 0 else 0  # rising = bad for gold
        score, used = score + vote, used + 1
        lines.append(f"{ICON[vote]} {name}: {value:.2f} ({change:+.2f})")
    if used < 2:
        call = "\u26aa NOT ENOUGH DATA"
    elif score > 0:
        call = "\U0001F7E2 UP (bullish)"
    elif score < 0:
        call = "\U0001F534 DOWN (bearish)"
    else:
        call = "\u26aa SIDEWAYS (mixed)"
    return "\n".join([f"<b>DIRECTION: {call}</b>", f"Score {score:+d} from {used} factors"] + lines)


def levels(p, call):
    """Support/resistance from daily gold futures, shifted to match the spot price."""
    chart = get("https://query1.finance.yahoo.com/v8/finance/chart/GC=F"
                "?range=3mo&interval=1d").json()["chart"]["result"][0]
    q = chart["indicators"]["quote"][0]
    days = [d for d in zip(chart["timestamp"], q["high"], q["low"], q["close"]) if None not in d]
    today = datetime.now(timezone.utc).date()
    days = [d for d in days if datetime.fromtimestamp(d[0], timezone.utc).date() < today][-20:]
    shift = p - chart["meta"]["regularMarketPrice"]  # futures minus spot gap
    _, high, low, close = days[-1]
    pivot = (high + low + close) / 3
    found = [pivot, 2 * pivot - low, 2 * pivot - high,
             pivot + high - low, pivot - (high - low),
             max(d[1] for d in days), min(d[2] for d in days)]
    found = [x + shift for x in found]
    above = sorted(x for x in found if x > p)[:2]
    below = sorted((x for x in found if x < p), reverse=True)[:2]

    def show(values):
        return " | ".join(f"${x:,.0f}" for x in values) or "none nearby"

    if "UP" in call and above:
        plan = f"Fundamentals lean up: a break above ${above[0]:,.0f} would support this."
    elif "DOWN" in call and below:
        plan = f"Fundamentals lean down: a break below ${below[0]:,.0f} would support this."
    else:
        plan = "No clear fundamental lean: wait for a break of either side."
    return (f"\U0001F4CA <b>Levels</b>\nResistance: {show(above)}\n"
            f"Support: {show(below)}\n{plan}")


def ema(values, n):
    out = [values[0]]
    for v in values[1:]:
        out.append(out[-1] + 2 / (n + 1) * (v - out[-1]))
    return out


def rsi(values, n=14):
    changes = [b - a for a, b in zip(values, values[1:])]
    gain = sum(max(c, 0) for c in changes[:n]) / n
    loss = sum(max(-c, 0) for c in changes[:n]) / n
    for c in changes[n:]:
        gain = (gain * (n - 1) + max(c, 0)) / n
        loss = (loss * (n - 1) + max(-c, 0)) / n
    return 100 * gain / (gain + loss) if gain + loss else 50


def technical(call):
    """Daily-chart indicators on completed days of gold futures."""
    chart = get("https://query1.finance.yahoo.com/v8/finance/chart/GC=F"
                "?range=1y&interval=1d").json()["chart"]["result"][0]
    today = datetime.now(timezone.utc).date()
    closes = [c for t, c in zip(chart["timestamp"], chart["indicators"]["quote"][0]["close"])
              if c is not None and datetime.fromtimestamp(t, timezone.utc).date() < today]
    if len(closes) < 60:
        raise ValueError("not enough price history")
    close, e20, e50 = closes[-1], ema(closes, 20)[-1], ema(closes, 50)[-1]
    macd = [a - b for a, b in zip(ema(closes, 12), ema(closes, 26))]
    momentum = macd[-1] - ema(macd, 9)[-1]
    strength = rsi(closes)

    trend = 1 if close > e20 > e50 else -1 if close < e20 < e50 else 0
    macd_vote = 1 if momentum > 0 else -1 if momentum < 0 else 0
    rsi_vote = 1 if strength > 55 else -1 if strength < 45 else 0
    score = trend + macd_vote + rsi_vote
    signal = "UP" if score >= 2 else "DOWN" if score <= -2 else "SIDEWAYS"

    note = " (oversold, bounce risk)" if strength < 30 else \
           " (overbought, pullback risk)" if strength > 70 else ""
    if signal != "SIDEWAYS" and signal in call:
        match = "Technicals and fundamentals agree."
    else:
        match = "No clear agreement with fundamentals: be careful."
    return "\n".join([
        f"\U0001F4C8 <b>Technical (daily): {signal}</b>",
        f"{ICON[trend]} Trend: EMA20 ${e20:,.0f}, EMA50 ${e50:,.0f}",
        f"{ICON[macd_vote]} MACD momentum: {momentum:+.1f}",
        f"{ICON[rsi_vote]} RSI 14: {strength:.0f}{note}",
        match])


def events():
    data = get("https://nfs.faireconomy.media/ff_calendar_thisweek.json").json()
    return [e for e in data if e["country"] == "USD" and e["impact"] == "High"]


def event_text(e):
    when = datetime.fromisoformat(e["date"]).astimezone(LOCAL)
    return (f"{when:%a %H:%M} {e['title']} "
            f"(forecast {e.get('forecast') or '-'}, previous {e.get('previous') or '-'})")


BUTTONS = {"📊 Gold": "/gold", "📰 News": "/news", "🎯 Signals": "/signals",
           "🧪 Backtest": "/backtest", "🛡 Risk": "/risk", "❓ Help": "/help",
           "🧠 Mindset": "/mind", "🔔 Alerts on": "/settings alerts on", "🔕 Alerts off": "/settings alerts off"}
names = list(BUTTONS)
KEYBOARD = json.dumps({"keyboard": [names[0:3], names[3:6], names[6:]],
                       "resize_keyboard": True, "is_persistent": True,
                       "input_field_placeholder": "Tap a button below"})


def reply(text):
    response = requests.post(f"https://api.telegram.org/bot{TOKEN}/sendMessage",
                             data={"chat_id": CHAT_ID, "text": text, "parse_mode": "HTML",
                                   "disable_web_page_preview": True, "reply_markup": KEYBOARD},
                             timeout=30)
    response.raise_for_status()
    payload = response.json()
    if not payload.get("ok"):
        raise RuntimeError(payload.get("description", "Telegram rejected the notification"))


def safe(fn):
    try:
        return fn()
    except Exception as error:
        print(f"{fn.__name__} failed: {type(error).__name__}")
        return None


KEYWORDS = re.compile(r"\b(fed|fomc|powell|inflation|cpi|pce|payrolls?|jobs|rates?|yields?|"
                      r"dollar|central banks?|tariffs?|war|sanctions|etf)\b", re.I)


def fundamental_alerts(state):
    """Push new headlines and new economic data as soon as a run sees them."""
    updates = []
    items = safe(lambda: news(30))
    if items:
        seen = state.get("seen")
        fresh = [(t, u) for t, u in items if t and KEYWORDS.search(t) and t not in (seen or [])]
        if seen is not None and fresh:  # first run only remembers, to avoid a flood
            updates.append("\U0001F6A8 <b>New fundamental news</b>\n" + "\n".join(
                f'\u2022 <a href="{html.escape(u)}">{html.escape(t[:70])}</a>'
                for t, u in fresh[:3]))
            fresh = fresh[:3]  # the rest go in the next run
        state["seen"] = ((seen or []) + [t for t, _ in fresh])[-300:]

    if time.time() - state.get("data_at", 0) < 3600 * 3:
        return updates
    state["data_at"] = time.time()
    for name, series in [("US real yield (10Y)", "DFII10"), ("US dollar index", "DTWEXBGS")]:
        try:
            value, change = fred(series)
        except Exception as error:
            print(f"data alert failed: {series}: {type(error).__name__}")
            continue
        old = state.get(series)
        if old is not None and round(value, 4) != old:
            effect = "bad for gold" if value > old else "good for gold"
            updates.append(f"\U0001F4E2 <b>New data: {name}</b>\n{old:.2f} \u2192 {value:.2f} ({effect})")
        state[series] = round(value, 4)
    return updates


def candles(rng, interval):
    chart = get("https://query1.finance.yahoo.com/v8/finance/chart/GC=F"
                f"?range={rng}&interval={interval}").json()["chart"]["result"][0]
    q = chart["indicators"]["quote"][0]
    rows = zip(chart["timestamp"], q["high"], q["low"], q["close"], q["volume"])
    return [r for r in rows if None not in r], chart["meta"]["regularMarketPrice"]


def volume_profile(bars, bins=40):
    """Approximate POC and 70% value area: each candle's volume is spread over its range."""
    low, high = min(b[2] for b in bars), max(b[1] for b in bars)
    size = (high - low) / bins or 1
    profile = [0.0] * bins
    for _, h, l, _, v in bars:
        first, last = int((l - low) / size), min(int((h - low) / size), bins - 1)
        first = min(first, last)
        for k in range(first, last + 1):
            profile[k] += v / (last - first + 1)
    poc = profile.index(max(profile))
    a, b, area = poc, poc, profile[poc]
    while area < 0.7 * sum(profile) and (a > 0 or b < bins - 1):
        down = profile[a - 1] if a > 0 else -1
        up = profile[b + 1] if b < bins - 1 else -1
        if up >= down:
            b, area = b + 1, area + up
        else:
            a, area = a - 1, area + down
    return low + (poc + 0.5) * size, low + (b + 1) * size, low + a * size  # POC, VAH, VAL


def base_signal(p, state):
    """BUY / SELL / WAIT from D1 trend, H1 profile, VWAP, RSI, news and fundamentals."""
    hours, market = candles("1mo", "60m")
    days, _ = candles("1y", "1d")
    if time.time() - hours[-1][0] > 3 * 3600:
        return "WAIT", "\u23f8 <b>SIGNAL: WAIT</b>\nMarket closed or data is old."
    shift = p - market  # futures minus spot
    done, last = hours[:-1], hours[-2][3]  # completed candles only
    recent = done[-120:]
    poc, vah, val = volume_profile(recent)
    vwap = sum((h + l + c) / 3 * v for _, h, l, c, v in recent) / (sum(r[4] for r in recent) or 1)
    atr = sum(max(b[1] - b[2], abs(b[1] - a[3]), abs(b[2] - a[3]))
              for a, b in zip(done[-15:], done[-14:])) / 14
    strength = rsi([b[3] for b in done])
    today = datetime.now(timezone.utc).date()
    daily = [d for d in days if datetime.fromtimestamp(d[0], timezone.utc).date() < today]
    trend_up = daily[-1][3] > ema([d[3] for d in daily], 50)[-1]
    prev_high, prev_low = daily[-1][1], daily[-1][2]

    candle, before = done[-1], done[-21:-1]
    top, bottom = max(b[1] for b in before), min(b[2] for b in before)
    if candle[1] > top and last < top:
        structure = "Liquidity sweep above recent high (rejection)"
    elif candle[2] < bottom and last > bottom:
        structure = "Liquidity sweep below recent low (rejection)"
    elif last > top:
        structure = "Break of structure UP"
    elif last < bottom:
        structure = "Break of structure DOWN"
    else:
        structure = "Inside recent range"

    soon = any(-1 < (datetime.fromisoformat(e["date"]) - datetime.now(LOCAL)).total_seconds() / 3600 < 4
               for e in state.get("calendar", []))
    fund = direction(p, state.get("daily_price")).splitlines()[0]
    side = "WAIT"
    if trend_up and last > poc and last > vwap and 50 < strength < 70 and "DOWN" not in fund:
        side = "BUY"
    if not trend_up and last < poc and last < vwap and 30 < strength < 50 and "UP" not in fund:
        side = "SELL"
    why = "All checks agree." if side != "WAIT" else "Checks do not agree."
    if soon:
        side, why = "WAIT", "High-impact US event close."
    if "calendar" not in state or "NOT ENOUGH" in fund:
        side, why = "WAIT", "Important data is missing."

    lines = [f"\U0001F3AF <b>SIGNAL: {side}</b>", why]
    if side != "WAIT":
        sign = 1 if side == "BUY" else -1
        lines += [f"Entry: ${p:,.0f}", f"Stop loss: ${p - sign * 1.5 * atr:,.0f}",
                  f"Take profit: ${p + sign * 3 * atr:,.0f}", "Risk at most 0.5% (reward/risk 1:2)"]
    lines += [f"D1 trend: {'up' if trend_up else 'down'} | H1 RSI: {strength:.0f}",
              f"POC ${poc + shift:,.0f} | VAH ${vah + shift:,.0f} | VAL ${val + shift:,.0f}",
              f"VWAP ${vwap + shift:,.0f} | ATR ${atr:,.0f}",
              f"Previous day: high ${prev_high + shift:,.0f}, low ${prev_low + shift:,.0f}",
              structure, "<i>Untested signal, not financial advice. No auto trading.</i>"]
    return side, "\n".join(lines)


def flush(state):
    """Send queued alerts; keep them for next time if the network fails."""
    queue = state.get("pending_updates", [])
    while queue:
        try:
            send(queue[0])
        except Exception as error:
            print(f"Telegram update failed: {type(error).__name__}")
            if getattr(getattr(error, "response", None), "status_code", 0) != 400:
                break  # temporary problem: try again later
        queue.pop(0)


def mood(p):
    """Our own 0-100 estimate: RSI and position in the 20-day range."""
    bars, market = candles("3mo", "1d")
    closes = [b[3] for b in bars[:-1]] + [market]
    low, high = min(b[2] for b in bars[-20:]), max(b[1] for b in bars[-20:])
    position = 100 * (market - low) / ((high - low) or 1)
    score = round(min(max((rsi(closes) + position) / 2, 0), 100))
    label = "Fear" if score < 35 else "Greed" if score > 65 else "Neutral"
    filled = round(score / 10)
    color = {"Fear": "\U0001F7E5", "Greed": "\U0001F7E9", "Neutral": "\U0001F7E8"}[label]
    return score, f"{color * filled}{chr(0x2B1C) * (10 - filled)} {score}/100 {label}"


def mindset(score, calendar):
    """One psychology tip that fits the current conditions."""
    now = datetime.now(LOCAL)
    if any(0 < (datetime.fromisoformat(e["date"]) - now).total_seconds() < 4 * 3600 for e in calendar):
        return "Big news is close. The first spike often tempts a rushed entry. Waiting is a decision too."
    if score is not None and score < 35:
        return "Fear is high. Don't panic sell or chase the drop, and don't buy just because it looks cheap."
    if score is not None and score > 65:
        return "Greed is high. Fear of missing out leads to late entries. Stick to your plan."
    return "No strong emotion in the market. Don't force a trade out of boredom."


def check(state):
    now = datetime.now(LOCAL)
    updates = []

    flush(state)

    p = safe(price)
    calendar = state.get("calendar", [])
    if time.time() - state.get("calendar_at", 0) > 3600 * 4:  # feed limits requests
        fresh = safe(events)
        state["calendar_at"] = time.time()
        if fresh is not None:
            calendar = state["calendar"] = fresh

    if p:
        last = state.get("price")
        if last is None:
            state["price"] = p
        elif abs(p - last) / last * 100 >= MOVE_ALERT:
            updates.append(
                f"\U0001F4B0 <b>Gold price update</b>\n"
                f"${last:,.2f} \u2192 ${p:,.2f} ({(p - last) / last * 100:+.2f}%)"
            )
            state["price"] = p

    warned = state.setdefault("warned", [])
    for e in calendar:
        minutes = (datetime.fromisoformat(e["date"]) - now).total_seconds() / 60
        key = e["title"] + e["date"]
        if 0 < minutes <= 60 and key not in warned:
            updates.append("\u23f0 <b>Event within 1 hour</b>\n" + event_text(e))
            warned.append(key)

    updates.extend(fundamental_alerts(state))

    if p:
        track(p, state)
    safe(lambda: commands(p, state))
    result = safe(lambda: signal(p, state)) if p else None
    if result and result[0] != state.get("signal"):
        if result[0] != "WAIT":
            updates.append(result[1])
        state["signal"] = result[0]

    state["pending_updates"] = state.get("pending_updates", []) + updates
    flush(state)

    today = now.date().isoformat()
    manual = os.getenv("GITHUB_EVENT_NAME") == "workflow_dispatch"  # Run workflow button
    if manual or (now.hour >= DAILY_HOUR and state.get("daily") != today):
        upcoming = [e for e in calendar if datetime.fromisoformat(e["date"]) > now]
        links = []
        for title, link in (safe(news) or []):
            headline, _, source = (title or "News").rpartition(" - ")
            headline = headline or source
            if len(headline) > 60:
                headline = headline[:57] + "..."
            links.append(f'\u2022 <a href="{html.escape(link)}">{html.escape(headline)}</a>')
        call = direction(p, state.get("daily_price"))
        zones = None
        if p:
            try:
                zones = levels(p, call.splitlines()[0])
            except Exception as error:
                print(f"levels failed: {type(error).__name__}: {error}")
        tech = None
        try:
            tech = technical(call.splitlines()[0])
        except Exception as error:
            print(f"technical failed: {type(error).__name__}: {error}")
        feeling = safe(lambda: mood(p)) if p else None
        last = state.get("daily_price")
        move = f" ({(p - last) / last * 100:+.2f}%)" if p and last else ""
        key_levels = [x for x in (zones or "").split("\n") if x.startswith(("Resistance", "Support"))]
        parts = [f"\U0001F4C5 <b>GOLD | {now:%a %d %b}</b>",
                 f"\U0001F4B0 <b>${p:,.2f}</b>{move}" if p else "Price unavailable",
                 "\n".join([
                     "\U0001F9ED Fundamentals: <b>" + call.splitlines()[0].split(": ", 1)[1],
                     tech.splitlines()[0] if tech else "Technical: unavailable"]),
                 "\U0001F321 <b>Mood</b>\n" + (feeling[1] if feeling else "Unavailable"),
                 "\n".join(key_levels) or "Levels: unavailable",
                 "\n".join("\u23f0 " + html.escape(event_text(e)) for e in upcoming[:2]),
                 "\n".join(links[:3]),
                 "\U0001F9E0 " + mindset(feeling[0] if feeling else None, calendar),
                 "<i>Tap Gold for details. Not financial advice.</i>"]
        parts = [x for x in parts if x]
        send("\n\n".join(parts))
        state["daily"] = today
        if p:
            state["daily_price"] = p


db = sqlite3.connect("gold.db")
db.executescript("""
create table if not exists signals(at text default current_timestamp, side text,
  entry real, sl real, tp real, result real);
create table if not exists notes(source text, text text);
create table if not exists settings(key text primary key, value text);""")
API = f"https://api.telegram.org/bot{TOKEN}"


def send(text):  # automatic messages can be muted; command replies cannot
    if db.execute("select value from settings where key='alerts'").fetchone() != ("off",):
        reply(text)


def extras(bars):
    lines = []
    for k in range(len(bars) - 1, 1, -1):  # latest Fair Value Gap (3 candles)
        a, c, later = bars[k - 2], bars[k], bars[k + 1:]
        if c[2] > a[1] and all(b[2] > a[1] for b in later):
            lines.append(f"Open bullish FVG: {a[1]:,.0f}-{c[2]:,.0f}")
            break
        if c[1] < a[2] and all(b[1] < a[2] for b in later):
            lines.append(f"Open bearish FVG: {c[1]:,.0f}-{a[2]:,.0f}")
            break
    highs, lows = [], []
    for k in range(2, len(bars) - 2):  # swing points
        window = bars[k - 2:k + 3]
        if bars[k][1] == max(b[1] for b in window):
            highs.append(bars[k][1])
        if bars[k][2] == min(b[2] for b in window):
            lows.append(bars[k][2])
    if len(highs) > 1 and len(lows) > 1:
        last = bars[-1][3]
        if highs[-1] < highs[-2] and lows[-1] < lows[-2] and last > highs[-1]:
            lines.append("CHoCH: possible turn UP")
        elif highs[-1] > highs[-2] and lows[-1] > lows[-2] and last < lows[-1]:
            lines.append("CHoCH: possible turn DOWN")
    low, high = min(b[2] for b in bars), max(b[1] for b in bars)
    size = (high - low) / 20 or 1
    volume = [0.0] * 20
    for b in bars:
        volume[min(int(((b[1] + b[2] + b[3]) / 3 - low) / size), 19)] += b[4]
    ranked = sorted(range(20), key=volume.__getitem__)
    node = lambda ks: ", ".join(f"{low + (k + .5) * size:,.0f}" for k in ks)
    lines += [f"High volume nodes: {node(ranked[-3:])}", f"Low volume nodes: {node(ranked[1:4])}"]
    return "\n".join(lines)


def signal(p, state):
    side, text = base_signal(p, state)
    try:
        bars, market = candles("1mo", "60m")
        shift = p - market
        bars = [(t, h + shift, l + shift, c + shift, v) for t, h, l, c, v in bars[:-1][-120:]]
        text += "\n\n" + extras(bars)
    except Exception as error:
        print(f"extras failed: {type(error).__name__}")
    open_trade = db.execute("select 1 from signals where result is null").fetchone()
    if side != "WAIT" and not open_trade:  # one simulated trade at a time
        value = lambda label: float(text.split(label + ": $")[1].split("\n")[0].replace(",", ""))
        db.execute("insert into signals(side,entry,sl,tp) values(?,?,?,?)",
                   (side, p, value("Stop loss"), value("Take profit")))
        db.commit()
    return side, text


def track(p, state):
    for row, side, sl, tp in db.execute(
            "select rowid,side,sl,tp from signals where result is null").fetchall():
        sign = 1 if side == "BUY" else -1
        result = 2 if (p - tp) * sign >= 0 else -1 if (p - sl) * sign <= 0 else None
        if result:
            state["pending_updates"] = state.get("pending_updates", []) + [
                f"\U0001F3AF <b>Signal closed: {side}</b>\nResult: {result:+d}R"
            ]
            db.execute("update signals set result=? where rowid=?", (result, row))
            db.commit()


def backtest():
    """Technical rules only: news and fundamentals are not replayed."""
    bars = candles("6mo", "60m")[0]
    days = candles("2y", "1d")[0]
    trades, busy = [], 0
    for i in range(120, len(bars) - 1):
        if i < busy:
            continue
        recent, last = bars[i - 119:i + 1], bars[i][3]
        past = [d[3] for d in days if d[0] < bars[i][0] - 86400]
        up = past[-1] > ema(past, 50)[-1]
        poc = volume_profile(recent)[0]
        vwap = sum((b[1] + b[2] + b[3]) / 3 * b[4] for b in recent) / (sum(b[4] for b in recent) or 1)
        strength = rsi([b[3] for b in recent])
        if up and last > max(poc, vwap) and 50 < strength < 70:
            sign = 1
        elif not up and last < min(poc, vwap) and 30 < strength < 50:
            sign = -1
        else:
            continue
        atr = sum(b[1] - b[2] for b in recent[-14:]) / 14
        for j in range(i + 1, len(bars)):
            worst, best = (bars[j][2], bars[j][1])[::sign]
            if (worst - last) * sign <= -1.5 * atr:  # both hit: count the loss
                result = -1
            elif (best - last) * sign >= 3 * atr:
                result = 2
            else:
                continue
            trades.append(result - 0.05)  # rough trading cost
            busy = j + 1
            break
        else:
            break
    if not trades:
        return "Backtest: no completed trades."
    wins = sum(t > 0 for t in trades)
    return (f"Backtest (about 6 months): {len(trades)} trades, {wins / len(trades):.0%} wins, "
            f"total {sum(trades):+.1f}R. Past results do not predict the future.")


def learn(source, text):
    parts = [text[i:i + 600] for i in range(0, len(text), 600)]
    db.executemany("insert into notes values(?,?)", [(source, x) for x in parts])
    db.commit()
    reply(f"Saved {len(parts)} note(s). Search them with /ask word")


def read_file(doc):
    path = requests.get(f"{API}/getFile", params={"file_id": doc["file_id"]},
                        timeout=30).json()["result"]["file_path"]
    data = requests.get(f"https://api.telegram.org/file/bot{TOKEN}/{path}", timeout=60).content
    name = doc.get("file_name", "file")
    if name.lower().endswith(".pdf"):
        from pypdf import PdfReader
        return name, " ".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(data)).pages)
    return name, data.decode("utf-8", "ignore")  # .txt, .srt video transcripts


def handle(message, state):
    if "document" in message:
        return learn(*read_file(message["document"]))
    text = message.get("text", "").strip()
    command, _, rest = BUTTONS.get(text, text).partition(" ")
    command = command.split("@")[0].lower()
    if command == "/gold":
        _, text = signal(price(), state)
        headlines = safe(lambda: news(3)) or []
        reply(text + "\n\n<b>News</b>\n" + "\n".join(
            f'• <a href="{html.escape(u)}">{html.escape(t[:70])}</a>' for t, u in headlines))
    elif command == "/news":
        reply("\n".join(f'• <a href="{html.escape(u)}">{html.escape(t[:70])}</a>'
                        for t, u in news()))
    elif command == "/signals":
        rows = db.execute("select at,side,entry,result from signals order by rowid desc limit 10").fetchall()
        done = [r[0] for r in db.execute("select result from signals where result is not null")]
        reply("\n".join(f"{a[:16]} {s} {e:,.0f}: {'open' if r is None else f'{r:+.0f}R'}"
                        for a, s, e, r in rows) + f"\nClosed: {len(done)}, total {sum(done):+.0f}R"
              if rows else "No signals yet.")
    elif command == "/settings":
        if rest in ("alerts on", "alerts off"):
            db.execute("insert or replace into settings values('alerts',?)", (rest.split()[1],))
            db.commit()
        reply("Use /settings alerts on or /settings alerts off. Saved.")
    elif command == "/learn" and rest:
        learn("note", rest)
    elif command == "/ask" and rest:
        found = db.execute("select source,text from notes where text like ? limit 3",
                           (f"%{rest}%",)).fetchall()
        reply("\n\n".join(f"<b>{html.escape(s)}</b>: {html.escape(t[:500])}" for s, t in found)
              or "Nothing found in your notes.")
    elif command == "/backtest":
        reply(backtest())
    elif command == "/mind":
        feeling = safe(lambda: mood(price()))
        reply((feeling[1] + "\n\n" if feeling else "")
              + "\U0001F9E0 " + mindset(feeling[0] if feeling else None, state.get("calendar", []))
              + "\n\nBefore any trade: Do I have a stop loss? Is the risk 0.5% or less? "
              "Am I trying to win back a loss?")
    elif command == "/risk":
        reply("Risk at most 0.5% per trade. Stop for the day after losing 1%.")
    else:
        reply("Tap a button below. You can also send a PDF, TXT or SRT file.")


def commands(p, state, wait=0):
    if p:
        track(p, state)
    response = requests.get(f"{API}/getUpdates",
                            params={"offset": state.get("offset", 0), "timeout": wait},
                            timeout=wait + 30)
    response.raise_for_status()
    payload = response.json()
    if not payload.get("ok"):
        raise RuntimeError(payload.get("description", "Telegram getUpdates failed"))
    updates = payload.get("result", [])
    answered = set()
    for update in updates:
        state["offset"] = update["update_id"] + 1
        # tell Telegram now, so this message is never delivered again
        requests.get(f"{API}/getUpdates", params={"offset": state["offset"], "limit": 1},
                     timeout=30)
        message = update.get("message", {})
        key = message.get("text") or message.get("document", {}).get("file_id")
        fresh = time.time() - message.get("date", 0) < 6 * 3600  # skip very old ones
        if str(message.get("chat", {}).get("id")) == CHAT_ID and fresh and key not in answered:
            answered.add(key)
            try:
                handle(message, state)
            except Exception as error:
                lines = [f.lineno for f in traceback.extract_tb(error.__traceback__)
                         if f.filename == __file__]
                # only the type and line numbers: error text could contain the token
                problem = (f"{message.get('text', 'file')[:30]} failed: "
                           f"{type(error).__name__}, lines {lines}")
                print(problem)
                reply(html.escape(problem))


class Webhook(BaseHTTPRequestHandler):
    last = {}

    def do_POST(self):
        try:
            body = json.loads(self.rfile.read(min(int(self.headers["Content-Length"]), 2000)))
            ok = (self.path == "/webhook/tradingview" and body["symbol"] == "XAUUSD"
                  and body["side"] in ("BUY", "SELL") and hmac.compare_digest(
                      str(body["secret"]).encode(), os.environ["WEBHOOK_SECRET"].encode()))
        except Exception:
            ok = False
        self.send_response(200 if ok else 403)
        self.end_headers()
        if ok and time.time() - self.last.get(body["side"], 0) > 300:  # no duplicates
            self.last[body["side"]] = time.time()
            reply(f"TradingView alert: {body['side']} XAUUSD (check with /gold)")


if __name__ == "__main__":
    state = {}
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE) as f:
            state = json.load(f)
    once = os.getenv("RUN_ONCE")
    if os.getenv("WEBHOOK_SECRET") and not once:
        server = HTTPServer(("127.0.0.1", 8000), Webhook)
        threading.Thread(target=server.serve_forever, daemon=True).start()
    checked = 0
    while True:
        try:
            if time.time() - checked > 300:
                checked = time.time()
                check(state)
            elif not once:
                commands(None, state, wait=50)  # near-instant replies
            with open(STATE_FILE, "w") as f:
                json.dump(state, f)
        except Exception as error:
            print(f"Check failed: {type(error).__name__}")
            with open(STATE_FILE, "w") as f:
                json.dump(state, f)
            if once:
                raise SystemExit(1)
            time.sleep(30)
        if once:
            break
