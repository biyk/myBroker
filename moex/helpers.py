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

def extract_listing(data):
    primary_date = None
    earliest = None
    if not data:
        return None, None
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
    return primary_date, earliest

def print_result(ticker, price, primary_date, earliest):
    print(f"Тикер: {ticker}")
    print(f"Текущая цена: {price}₽" if price else "Текущая цена: N/A")
    if primary_date:
        print(f"Листинг TQBR: {primary_date}")
    if earliest:
        print(f"Самая ранняя (все доски): {earliest}")
