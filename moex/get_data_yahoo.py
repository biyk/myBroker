import sys
sys.path.insert(0, "moex")
from helpers import load_env, print_result
import time
import subprocess
import json
import os

load_env()

if len(sys.argv) < 2:
    print("Usage: python moex/get_data_yahoo.py TICKER")
    sys.exit(1)

ticker = sys.argv[1].upper()

proxy = os.getenv("PROXY")
cmd = ["curl.exe", "-s", "--connect-timeout", "15", "--max-time", "20"]
cmd += ["-A", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"]
if proxy:
    cmd += ["--socks5", proxy.replace("socks5://", "")]

url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}.ME?interval=1d&range=1d"
result = subprocess.run(cmd + [url], capture_output=True, text=True)

price = None
if result.returncode == 0 and result.stdout.strip():
    try:
        data = json.loads(result.stdout)
        meta = data.get("chart", {}).get("result", [{}])[0].get("meta", {})
        price = meta.get("regularMarketPrice")
    except (json.JSONDecodeError, IndexError, TypeError):
        pass

print_result(ticker, price, None, None)
