import sys, os, subprocess, json
# запуск по пути (python lib/moex/get_data_yahoo.py) требует корня проекта в sys.path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))
from lib.moex.helpers import load_env, print_result

def fetch_price(ticker):
    proxy = os.getenv("PROXY")
    cmd = ["curl.exe", "-sk", "--connect-timeout", "15", "--max-time", "20"]
    cmd += ["-A", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"]
    if proxy:
        cmd += ["--socks5", proxy.replace("socks5://", "")]
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}.ME?interval=1d&range=1d"
    result = subprocess.run(cmd + [url], capture_output=True, text=True)
    if result.returncode == 0 and result.stdout.strip():
        try:
            data = json.loads(result.stdout)
            meta = data.get("chart", {}).get("result", [{}])[0].get("meta", {})
            return meta.get("regularMarketPrice")
        except (json.JSONDecodeError, IndexError, TypeError):
            pass
    return None

if __name__ == "__main__":
    load_env()
    ticker = sys.argv[1].upper() if len(sys.argv) >= 2 else exit(print("Usage: python lib/moex/get_data_yahoo.py TICKER"))
    print_result(ticker, fetch_price(ticker))
