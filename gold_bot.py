"""Gold updates to Telegram. Install: pip install requests
Set TELEGRAM_TOKEN and TELEGRAM_CHAT_ID, then run: python gold_bot.py
"""
import html, json, os, re, time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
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


def send(text):
    requests.post(f"https://api.telegram.org/bot{TOKEN}/sendMessage",
                  data={"chat_id": CHAT_ID, "text": text, "parse_mode": "HTML",
                        "disable_web_page_preview": True},
                  timeout=30).raise_for_status()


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
    items = safe(lambda: news(30))
    if items:
        seen = state.get("seen")
        fresh = [(t, u) for t, u in items if t and KEYWORDS.search(t) and t not in (seen or [])]
        if seen is not None and fresh:  # first run only remembers, to avoid a flood
            send("\U0001F6A8 <b>New fundamental news</b>\n" + "\n".join(
                f'\u2022 <a href="{html.escape(u)}">{html.escape(t[:70])}</a>'
                for t, u in fresh[:3]))
            fresh = fresh[:3]  # the rest go in the next run
        state["seen"] = ((seen or []) + [t for t, _ in fresh])[-300:]

    if time.time() - state.get("data_at", 0) < 3600 * 3:
        return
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
            send(f"\U0001F4E2 <b>New data: {name}</b>\n{old:.2f} \u2192 {value:.2f} ({effect})")
        state[series] = round(value, 4)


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


def signal(p, state):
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


def commands(p, state):
    """Answer messages from your own chat (on the next run)."""
    url = f"https://api.telegram.org/bot{TOKEN}/getUpdates?offset={state.get('offset', 0)}"
    for update in requests.get(url, timeout=30).json().get("result", []):
        state["offset"] = update["update_id"] + 1
        message = update.get("message", {})
        if str(message.get("chat", {}).get("id")) != CHAT_ID:
            continue
        command = message.get("text", "").split("@")[0].strip().lower()
        if command == "/gold":
            result = safe(lambda: signal(p, state)) if p else None
            send(result[1] if result else "Analysis unavailable right now.")
        elif command == "/news":
            send("\n".join(f'\u2022 <a href="{html.escape(u)}">{html.escape(t[:70])}</a>'
                           for t, u in safe(news) or []) or "News unavailable.")
        elif command == "/risk":
            send("Risk at most 0.5% per trade. Stop trading for the day after losing 1%.\n"
                 "Size = money at risk / (stop distance x value of $1 move per lot, from your broker).")
        elif command in ("/start", "/help"):
            send("/gold analysis and signal\n/news latest news\n/risk risk rules\n"
                 "Replies can take 15 minutes or more.")


def check(state):
    now = datetime.now(LOCAL)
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
            send(f"Gold moved {(p - last) / last * 100:+.2f}% to ${p:,.2f}")
            state["price"] = p

    warned = state.setdefault("warned", [])
    for e in calendar:
        minutes = (datetime.fromisoformat(e["date"]) - now).total_seconds() / 60
        key = e["title"] + e["date"]
        if 0 < minutes <= 60 and key not in warned:
            send("Event within 1 hour:\n" + event_text(e))
            warned.append(key)

    fundamental_alerts(state)

    safe(lambda: commands(p, state))
    result = safe(lambda: signal(p, state)) if p else None
    if result and result[0] != state.get("signal"):
        if result[0] != "WAIT":
            send(result[1])
        state["signal"] = result[0]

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
        parts = [f"\U0001F4C5 <b>GOLD DAILY | {now:%a %d %b %Y}</b>",
                 f"\U0001F4B0 <b>${p:,.2f}</b> per oz" if p else "Price unavailable",
                 call,
                 tech or "Technical: unavailable",
                 zones or "Levels: unavailable",
                 "\u23f0 <b>Key US events (Addis time)</b>\n"
                 + ("\n".join("\u2022 " + html.escape(event_text(e)) for e in upcoming)
                    or "None found"),
                 "\U0001F4F0 <b>News</b>\n" + ("\n".join(links) or "Unavailable"),
                 "<i>Rule-based estimate, not financial advice.</i>"]
        send("\n\n".join(parts))
        state["daily"] = today
        if p:
            state["daily_price"] = p


if __name__ == "__main__":
    state = {}
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE) as f:
            state = json.load(f)
    while True:
        try:
            check(state)
            with open(STATE_FILE, "w") as f:
                json.dump(state, f)
        except Exception as error:
            print(f"Check failed: {type(error).__name__}")  # keeps token out of logs
            if os.getenv("RUN_ONCE"):
                raise SystemExit(1)
        if os.getenv("RUN_ONCE"):  # GitHub Actions: one check, then stop
            break
        time.sleep(300)
