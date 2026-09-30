import sys, os, time, subprocess, json

sys.stdin.reconfigure(encoding='utf-8', errors='replace')
sys.stdout.reconfigure(encoding='utf-8', errors='replace')
sys.stderr.reconfigure(encoding='utf-8', errors='replace')

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lib.moex.helpers import load_env
load_env()

from lib.moex.price_cache import get_cached_price, set_cached_price
from lib.moex.get_data_direct import fetch_price as fetch_direct
from lib.moex.get_data_proxy import fetch_price as fetch_proxy
from lib.moex.get_data_requests import fetch_price as fetch_req
from lib.moex.get_data_requests_proxy import fetch_price as fetch_req_proxy
from lib.moex.get_data_yahoo import fetch_price as fetch_yahoo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOCK_FILE = os.path.join(ROOT, "price_cache", ".lock")


def _lock_wait():
    while True:
        if not os.path.exists(LOCK_FILE):
            break
        try:
            with open(LOCK_FILE) as f:
                pid = int(f.read().strip())
        except (ValueError, IOError):
            break
        try:
            r = subprocess.run(["tasklist", "/FI", f"PID eq {pid}"],
                                capture_output=True, timeout=5)
            if r.returncode != 0 or "PID" not in r.stdout.decode("cp1251", errors="replace"):
                break
            time.sleep(0.5)
        except Exception:
            break


def _lock_acquire():
    os.makedirs(os.path.dirname(LOCK_FILE), exist_ok=True)
    with open(LOCK_FILE, "w") as f:
        f.write(str(os.getpid()))


def _lock_release():
    try:
        if os.path.exists(LOCK_FILE):
            os.remove(LOCK_FILE)
    except Exception:
        pass


SOURCES = [
    ("MOEX direct",        fetch_direct),
    ("MOEX via proxy",     fetch_proxy),
    ("Requests (direct)",  fetch_req),
    ("Requests (proxy)",    fetch_req_proxy),
    ("Yahoo Finance",      fetch_yahoo),
]

# §4.2: --json — одна строка JSON в stdout, машинные потребители (check_signal.py,
# lib/prices.py) не разбирают человекочитаемый вывод по подстроке.
_args = [a for a in sys.argv[1:] if not a.startswith("--")]
JSON_MODE = "--json" in sys.argv[1:]
if not _args:
    print("Usage: python -m lib.get_moex_data [--json] TICKER")
    sys.exit(1)

ticker = _args[0].upper()


def emit_json(obj):
    if JSON_MODE:
        print(json.dumps(obj, ensure_ascii=False))


cached = get_cached_price(ticker)
if cached is not None:
    if JSON_MODE:
        emit_json({"ticker": ticker, "price": float(cached), "source": "cache", "cached": True})
    else:
        print(f"[✓] Cache")
        print(f"Тикер: {ticker}")
        print(f"Текущая цена: {cached}₽")
    sys.exit(0)

_lock_wait()
_lock_acquire()

try:
    for name, fn in SOURCES:
        try:
            price = fn(ticker)
            if price is not None:
                set_cached_price(ticker, price)
                if JSON_MODE:
                    emit_json({"ticker": ticker, "price": float(price), "source": name, "cached": False})
                else:
                    print(f"[✓] {name}")
                    print(f"Тикер: {ticker}")
                    print(f"Текущая цена: {price}₽")
                time.sleep(1)
                sys.exit(0)
            else:
                if not JSON_MODE:
                    print(f"[✗] {name}")
        except Exception:
            if not JSON_MODE:
                print(f"[✗] {name}")

    if JSON_MODE:
        emit_json({"ticker": ticker, "price": None, "source": None, "error": "Все источники недоступны"})
        sys.exit(1)
    print("Все источники недоступны")
    print("Тикер: " + ticker)
    print("Текущая цена: N/A")
finally:
    _lock_release()
