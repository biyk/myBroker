import requests
import json
import sys
import os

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
PROXY = os.getenv("PROXY")
proxies = {"http": PROXY, "https": PROXY} if PROXY else {}

if len(sys.argv) < 2:
    print("Usage: python get_moex_data.py TICKER")
    sys.exit(1)

ticker = sys.argv[1].upper()

# Current price
url1 = f"https://iss.moex.com/iss/engines/stock/markets/shares/securities/{ticker}.json"
params1 = {"iss.meta": "off", "iss.only": "marketdata", "marketdata.columns": "SECID,BOARDID,LAST"}
r1 = requests.get(url1, params=params1, proxies=proxies, timeout=15)
price = None
if r1.ok:
    data = r1.json()
    for row in data.get("marketdata", {}).get("data", []):
        if row[1] == "TQBR" and row[2] is not None:
            price = row[2]
            break
    if price is None:
        for row in data.get("marketdata", {}).get("data", []):
            if row[2] is not None:
                price = row[2]
                break

# Listing date
url2 = f"https://iss.moex.com/iss/securities/{ticker}.json"
params2 = {"iss.meta": "off", "iss.only": "boards", "boards.columns": "boardid,listed_from,history_from,is_primary"}
r2 = requests.get(url2, params=params2, proxies=proxies, timeout=15)
primary_date = None
earliest = None
if r2.ok:
    data = r2.json()
    for row in data.get("boards", {}).get("data", []):
        board = row[0]
        listed = row[1]
        history = row[2]
        is_primary = row[3]
        if (board == "TQBR" or is_primary == 1) and listed:
            primary_date = listed
        if listed and (earliest is None or listed < earliest):
            earliest = listed
        if history and (earliest is None or history < earliest):
            earliest = history

print(f"Тикер: {ticker}")
print(f"Текущая цена: {price}₽" if price else "Текущая цена: N/A")
if primary_date:
    print(f"Листинг TQBR: {primary_date}")
if earliest:
    print(f"Самая ранняя (все доски): {earliest}")
