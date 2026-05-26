import sys
sys.path.insert(0, "moex")
from helpers import load_env, print_result
import requests
import time
import urllib3
import os

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
load_env()

if len(sys.argv) < 2:
    print("Usage: python moex/get_data_requests_proxy.py TICKER")
    sys.exit(1)

ticker = sys.argv[1].upper()

proxy_url = os.getenv("PROXY")
proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else {}

session = requests.Session()
session.verify = False
session.trust_env = False

url1 = f"https://iss.moex.com/iss/engines/stock/markets/shares/securities/{ticker}.json"
params1 = {"iss.meta": "off", "iss.only": "marketdata", "marketdata.columns": "SECID,BOARDID,LAST"}
price = None
try:
    r1 = session.get(url1, params=params1, proxies=proxies, timeout=15)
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
except Exception:
    pass

time.sleep(1)

url2 = f"https://iss.moex.com/iss/securities/{ticker}.json"
params2 = {"iss.meta": "off", "iss.only": "boards", "boards.columns": "boardid,listed_from,history_from,is_primary"}
primary_date = None
earliest = None
try:
    r2 = session.get(url2, params=params2, proxies=proxies, timeout=15)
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
except Exception:
    pass

print_result(ticker, price, primary_date, earliest)
