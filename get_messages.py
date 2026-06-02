import requests
import json
import sys
import os

sys.stdout.reconfigure(encoding='utf-8', errors='replace')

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
    configs = [{"proxies": {}, "label": "direct"}]
    if PROXY:
        configs.insert(0, {"proxies": {"http": PROXY, "https": PROXY}, "label": "proxy"})
    for cfg in configs:
        try:
            r = requests.get(url, params=params, timeout=15, proxies=cfg["proxies"])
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
