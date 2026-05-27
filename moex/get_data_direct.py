import sys
sys.path.insert(0, "moex")
from helpers import load_env, curl_get, extract_price, print_result

load_env()

if len(sys.argv) < 2:
    print("Usage: python moex/get_data_direct.py TICKER")
    sys.exit(1)

ticker = sys.argv[1].upper()

url1 = f"https://iss.moex.com/iss/engines/stock/markets/shares/securities/{ticker}.json?iss.meta=off&iss.only=marketdata&marketdata.columns=SECID,BOARDID,LAST"
data1 = curl_get(url1, proxy=False)
price = extract_price(data1)

print_result(ticker, price)
