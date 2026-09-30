import sys, os
# запуск по пути (python lib/moex/get_data_requests_proxy.py) требует корня проекта в sys.path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))
from lib.moex.helpers import load_env, print_result, fetch_price_requests

def fetch_price(ticker):
    return fetch_price_requests(ticker, use_proxy=True)

if __name__ == "__main__":
    load_env()
    ticker = sys.argv[1].upper() if len(sys.argv) >= 2 else exit(print("Usage: python lib/moex/get_data_requests_proxy.py TICKER"))
    print_result(ticker, fetch_price(ticker))
