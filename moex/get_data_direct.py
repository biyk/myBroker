import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from moex.helpers import load_env, curl_get, extract_price, print_result, make_moex_url

def fetch_price(ticker):
    data = curl_get(make_moex_url(ticker), proxy=False)
    return extract_price(data)

if __name__ == "__main__":
    load_env()
    ticker = sys.argv[1].upper() if len(sys.argv) >= 2 else exit(print("Usage: python moex/get_data_direct.py TICKER"))
    print_result(ticker, fetch_price(ticker))
