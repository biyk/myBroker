import json, os
from datetime import date

CACHE_DIR = "price_cache"


def _path(ticker):
    d = date.today().strftime("%Y%m%d")
    return os.path.join(CACHE_DIR, f"{ticker.upper()}_{d}.json")


def get_cached_price(ticker):
    p = _path(ticker)
    if not os.path.exists(p):
        return None
    try:
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
        return data.get("price")
    except Exception:
        return None


def set_cached_price(ticker, price):
    os.makedirs(CACHE_DIR, exist_ok=True)
    p = _path(ticker)
    with open(p, "w", encoding="utf-8") as f:
        json.dump({
            "ticker": ticker.upper(),
            "price": price,
            "date": str(date.today()),
        }, f)
