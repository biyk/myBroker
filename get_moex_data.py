import subprocess
import sys
import os

sys.stdin.reconfigure(encoding='utf-8', errors='replace')
sys.stdout.reconfigure(encoding='utf-8', errors='replace')
sys.stderr.reconfigure(encoding='utf-8', errors='replace')

SOURCES = [
    {"name": "MOEX direct",      "script": "moex/get_data_direct.py"},
    {"name": "MOEX via proxy",   "script": "moex/get_data_proxy.py"},
    {"name": "Requests (direct)", "script": "moex/get_data_requests.py"},
    {"name": "Requests (proxy)",   "script": "moex/get_data_requests_proxy.py"},
    {"name": "Yahoo Finance",     "script": "moex/get_data_yahoo.py"},
]

if len(sys.argv) < 2:
    print("Usage: python get_moex_data.py TICKER")
    sys.exit(1)

ticker = sys.argv[1].upper()

for source in SOURCES:
    result = subprocess.run(
        [sys.executable, source["script"], ticker],
        capture_output=True, text=False, timeout=60
    )
    stdout = result.stdout.decode("utf-8", errors="replace").strip()
    lines = [l for l in stdout.split("\n") if l.strip()]
    price_line = next((l for l in lines if "Текущая цена:" in l), "")
    has_price = "N/A" not in price_line

    if has_price:
        print(f"[✓] {source['name']}")
        print(stdout)
        sys.exit(0)
    else:
        print(f"[✗] {source['name']}")

print("Все источники недоступны")
print("Тикер: " + ticker)
print("Текущая цена: N/A")
