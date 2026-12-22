"""Gold updates to Telegram. Install: pip install requests
Set TELEGRAM_TOKEN and TELEGRAM_CHAT_ID, then run: python gold_bot.py
"""
import html, json, os, time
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


def news():
    url = ("https://news.google.com/rss/search?q=gold+price+OR+XAUUSD+OR+"
           "Federal+Reserve+when:1d&hl=en-US&gl=US&ceid=US:en")
    items = ET.fromstring(get(url).content).findall(".//item")
    return [(i.findtext("title"), i.findtext("link")) for i in items[:5]]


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
        parts = [f"\U0001F4C5 <b>GOLD DAILY | {now:%a %d %b %Y}</b>",
                 f"\U0001F4B0 <b>${p:,.2f}</b> per oz" if p else "Price unavailable",
                 call,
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
