import sys, os

sys.stdin.reconfigure(encoding='utf-8', errors='replace')
sys.stdout.reconfigure(encoding='utf-8', errors='replace')
sys.stderr.reconfigure(encoding='utf-8', errors='replace')

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from moex.helpers import load_env
load_env()

from moex.price_cache import get_cached_price, set_cached_price
from moex.get_data_direct import fetch_price as fetch_direct
from moex.get_data_proxy import fetch_price as fetch_proxy
from moex.get_data_requests import fetch_price as fetch_req
from moex.get_data_requests_proxy import fetch_price as fetch_req_proxy
from moex.get_data_yahoo import fetch_price as fetch_yahoo

SOURCES = [
    ("MOEX direct",        fetch_direct),
    ("MOEX via proxy",     fetch_proxy),
    ("Requests (direct)",  fetch_req),
    ("Requests (proxy)",    fetch_req_proxy),
    ("Yahoo Finance",      fetch_yahoo),
]

if len(sys.argv) < 2:
    print("Usage: python get_moex_data.py TICKER")
    sys.exit(1)

ticker = sys.argv[1].upper()

cached = get_cached_price(ticker)
if cached is not None:
    print(f"[✓] Cache")
    print(f"Тикер: {ticker}")
    print(f"Текущая цена: {cached}₽")
    sys.exit(0)

for name, fn in SOURCES:
    try:
        price = fn(ticker)
        if price is not None:
            set_cached_price(ticker, price)
            print(f"[✓] {name}")
            print(f"Тикер: {ticker}")
            print(f"Текущая цена: {price}₽")
            sys.exit(0)
        else:
            print(f"[✗] {name}")
    except Exception:
        print(f"[✗] {name}")

print("Все источники недоступны")
print("Тикер: " + ticker)
print("Текущая цена: N/A")
