"""Gold updates to Telegram. Install: pip install requests
Set TELEGRAM_TOKEN and TELEGRAM_CHAT_ID, then run: python gold_bot.py
"""
import json, os, time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
import requests

TOKEN = os.environ["TELEGRAM_TOKEN"]
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]
LOCAL = timezone(timedelta(hours=3))  # Addis Ababa time
DAILY_HOUR = 8                        # daily report time
MOVE_ALERT = 0.5                      # alert on this % price move
STATE_FILE = "state.json"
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


def analysis():
    """Simple rule: higher real yields or a stronger dollar usually weigh on gold."""
    lines = []
    for name, series in [("US 10Y real yield", "DFII10"), ("US dollar index", "DTWEXBGS")]:
        try:
            value, change = fred(series)
        except Exception as error:
            print(f"analysis failed: {series}: {type(error).__name__}: {error}")
            lines.append(f"{name}: unavailable")
            continue
        effect = "negative for gold" if change > 0 else "positive for gold" if change < 0 else "neutral"
        lines.append(f"{name}: {value:.2f} ({change:+.2f}) = {effect}")
    return "\n".join(lines)


def events():
    data = get("https://nfs.faireconomy.media/ff_calendar_thisweek.json").json()
    return [e for e in data if e["country"] == "USD" and e["impact"] == "High"]


def event_text(e):
    when = datetime.fromisoformat(e["date"]).astimezone(LOCAL)
    return (f"{when:%a %H:%M} {e['title']} "
            f"(forecast {e.get('forecast') or '-'}, previous {e.get('previous') or '-'})")


def send(text):
    requests.post(f"https://api.telegram.org/bot{TOKEN}/sendMessage",
                  data={"chat_id": CHAT_ID, "text": text[:4000]},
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
    if now.hour >= DAILY_HOUR and state.get("daily") != today:
        parts = [f"GOLD DAILY {today}",
                 f"Price: ${p:,.2f}/oz" if p else "Price: unavailable",
                 safe(analysis) or "Analysis: unavailable",
                 "High-impact USD events this week:",
                 "\n".join(map(event_text, calendar)) or "None found",
                 "News:"]
        parts += [f"- {t}\n{link}" for t, link in (safe(news) or [])]
        send("\n\n".join(parts))
        state["daily"] = today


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
