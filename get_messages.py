import requests
import json
import sys
import os
import re
from datetime import datetime, timedelta

sys.stdout.reconfigure(encoding='utf-8', errors='replace')

def load_env():
    if not os.path.exists(".env"):
        return
    with open(".env", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            key, _, val = line.partition("=")
            os.environ[key.strip()] = val.strip().strip('"').strip("'")

load_env()

TOKEN = os.getenv("BOT_TOKEN")
TARGET_USERNAME = os.getenv("TARGET_USERNAME", "biyk_im")
PROXY = os.getenv("PROXY")

if not TOKEN:
    print("Error: BOT_TOKEN not set in .env")
    exit(1)

API_URL = f"https://api.telegram.org/bot{TOKEN}"

INSTRUMENT_MAP = {
    "Татнефть": "TATN",
    "Совкомфлот": "FLOT",
    "Северсталь": "CHMF",
    "НЛМК": "NLMK",
    "ММК": "MAGN",
    "Мечел": "MTLR",
    "Газпром": "GAZP",
    "Сбербанк": "SBER",
    "Лукойл": "LKOH",
    "Роснефть": "ROSN",
    "Яндекс": "YNDX",
}

if PROXY:
    proxies = {"http": PROXY, "https": PROXY}
else:
    proxies = {}

def get_updates():
    r = requests.get(f"{API_URL}/getUpdates", timeout=15, proxies=proxies)
    if not r.ok:
        print(f"Error: {r.status_code} - {r.text}")
        exit(1)
    data = r.json()
    if not data.get("ok"):
        print(f"API error: {data}")
        exit(1)
    return data.get("result", [])

def get_moex_price(ticker):
    url = f"https://iss.moex.com/iss/engines/stock/markets/shares/securities/{ticker}.json"
    params = {
        "iss.meta": "off",
        "iss.only": "marketdata",
        "marketdata.columns": "SECID,BOARDID,LAST",
    }
    r = requests.get(url, params=params, proxies=proxies, timeout=15)
    if not r.ok:
        return None
    data = r.json()
    for row in data.get("marketdata", {}).get("data", []):
        if row[1] == "TQBR" and row[2] is not None:
            return float(row[2])
    for row in data.get("marketdata", {}).get("data", []):
        if row[2] is not None:
            return float(row[2])
    return None

def find_name_by_hashtag(hashtag):
    for name, ticker in INSTRUMENT_MAP.items():
        if name.lower() in hashtag.lower() or hashtag.lower() in name.lower():
            return name, ticker
    return None, None

def parse_instruments(caption):
    results = []
    patterns = [
        r'целевую\s*цен[уы]\s*(?:по\s*(?:обыкновенной\s*)?акции\s*)?#(\w+)\s*(?:на\s*горизонте\s*года)?.*?с\s*([\d\s]+)\s*(?:до|на)\s*([\d\s]+)\s*руб',
        r'целев[ая]+\s*цен[аы]+\s*(?:для\s*)?#(\w+)\s*(?:на\s*горизонте\s*года)?.*?с\s*([\d\s]+)\s*(?:до|на)\s*([\d\s]+)\s*руб',
    ]
    for pattern in patterns:
        for match in re.finditer(pattern, caption, re.IGNORECASE | re.DOTALL):
            hashtag = match.group(1)
            target_str = match.group(3).replace(" ", "")
            try:
                target = float(target_str)
            except ValueError:
                continue
            name, ticker = find_name_by_hashtag(hashtag)
            if not ticker:
                # try to get ticker from the list by checking if instrument name contains the hashtag
                for n, t in INSTRUMENT_MAP.items():
                    if hashtag.lower() == n.lower():
                        name, ticker = n, t
                        break
                if not ticker:
                    name = hashtag
                    ticker = hashtag
            results.append({"name": name or hashtag, "ticker": ticker, "target": target})
    return results

updates = get_updates()
target_messages = []
for update in updates:
    if "message" not in update:
        continue
    msg = update["message"]
    user = msg.get("from", {})
    if user.get("username", "").lower() == TARGET_USERNAME.lower():
        target_messages.append(msg)

if not target_messages:
    print(f"No messages from @{TARGET_USERNAME} found.")
    exit(0)

last = target_messages[-1]
caption = last.get("caption") or last.get("text") or ""
if not caption:
    print("Last message has no text/caption.")
    exit(0)

msg_date = last.get("forward_date") or last.get("date", 0)
msg_dt = datetime.fromtimestamp(msg_date)
target_date = msg_dt + timedelta(days=365)

instruments = parse_instruments(caption)
if not instruments:
    print("No instruments with target prices found in the message.")
    exit(0)

print()
for inst in instruments:
    current = get_moex_price(inst["ticker"])
    if current is None:
        print(f"  (could not fetch current price for {inst['ticker']})")
        sl = f"{inst['target'] * 0.9:.1f}"
        cur_str = "N/A"
    else:
        sl = f"{current * 0.9:.1f}"
        cur_str = f"{current:.1f}"

    print("=" * 50)
    print(f"  Инструмент: {inst['name']} ({inst['ticker']})")
    print(f"  Таргет: {inst['target']:.0f}₽")
    print(f"  Дата: {target_date.strftime('%Y-%m-%d')}")
    print(f"  СтопЛосс: {sl}₽")
    print(f"  Текущая цена: {cur_str}₽")
    print("=" * 50)
    print()
