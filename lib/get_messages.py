import requests
import json
import sys
import os

sys.stdout.reconfigure(encoding='utf-8', errors='replace')

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lib.moex.helpers import load_env

load_env()

TOKEN = os.getenv("BOT_TOKEN")
TARGET_USERNAME = os.getenv("TARGET_USERNAME", "biyk_im")
PROXY = os.getenv("PROXY")
MARK_READ = os.getenv("MARK_READ", "0")

if not TOKEN:
    print("Error: BOT_TOKEN not set in .env")
    exit(1)

API_URL = f"https://api.telegram.org/bot{TOKEN}"

def try_fetch(url, params=None):
    configs = []
    if PROXY:
        configs.append({"proxies": {"http": PROXY, "https": PROXY}, "label": "proxy", "timeout": 15})
    configs.append({"proxies": {}, "label": "direct", "timeout": 5})
    for cfg in configs:
        try:
            r = requests.get(url, params=params, timeout=cfg["timeout"], proxies=cfg["proxies"])
            if r.ok:
                return r, cfg["label"]
        except requests.RequestException:
            continue
    return None, None

r, mode = try_fetch(f"{API_URL}/getUpdates")
if not r:
    print("Error: Telegram API unreachable (direct and proxy both failed)")
    exit(1)

data = r.json()
if not data.get("ok") or not data.get("result"):
    print("No messages found.")
    exit(0)

found = False
for update in data["result"]:
    update_id = update.get("update_id", 0)
    if "message" not in update:
        continue
    msg = update["message"]
    user = msg.get("from", {})
    if user.get("username", "").lower() == TARGET_USERNAME.lower():
        print(json.dumps(msg, indent=2, ensure_ascii=False))
        found = True
        if MARK_READ == "1":
            try_fetch(f"{API_URL}/getUpdates", params={"offset": update_id + 1})
        break

if not found:
    print("No messages found.")
