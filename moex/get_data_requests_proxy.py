import sys
sys.path.insert(0, "moex")
from helpers import load_env, print_result
import requests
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

print_result(ticker, price)
