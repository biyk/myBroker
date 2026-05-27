import json
import os
import subprocess
import sys

sys.stdin.reconfigure(encoding='utf-8', errors='replace')
sys.stdout.reconfigure(encoding='utf-8', errors='replace')
sys.stderr.reconfigure(encoding='utf-8', errors='replace')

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

def curl_get(url, proxy=False, timeout=20):
    cmd = ["curl.exe", "-s", "--connect-timeout", "15", "--max-time", str(timeout)]
    if proxy:
        proxy_url = os.getenv("PROXY")
        if proxy_url:
            cmd += ["--socks5", proxy_url.replace("socks5://", "")]
    result = subprocess.run(cmd + [url], capture_output=True, text=True)
    if result.returncode != 0 or not result.stdout.strip():
        return None
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        return None

def is_success(result):
    return result is not None and "marketdata" in result

def extract_price(data):
    if not data:
        return None
    for row in data.get("marketdata", {}).get("data", []):
        if row[1] == "TQBR" and row[2] is not None:
            return row[2]
    for row in data.get("marketdata", {}).get("data", []):
        if row[2] is not None:
            return row[2]
    return None

def print_result(ticker, price):
    print(f"Тикер: {ticker}")
    print(f"Текущая цена: {price}₽" if price else "Текущая цена: N/A")
