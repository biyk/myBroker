# -*- coding: utf-8 -*-
"""Регресс §4.2: `--json` из get_moex_data.py, структурный разбор в lib/prices.py
и check_signal.py, явная обработка TimeoutExpired.

Всё офлайн: сеть не дёргаем — get_moex_data.py вызывается с уже записанным кэшем
(он читает price_cache/<TICKER>_<TODAY>.json и выходит раньше, чем доходит до ISS).
"""
import json
import os
import shutil
import subprocess
import sys
import types
from datetime import date

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)
sys.stdout.reconfigure(encoding="utf-8")

TEST_DIR = "temp/struct_price_test"
shutil.rmtree(TEST_DIR, ignore_errors=True)
os.makedirs(TEST_DIR, exist_ok=True)

FAILS = []


def check(name, cond, detail=""):
    icon = "✓" if cond else "✗"
    extra = f"   [{detail}]" if detail and not cond else ""
    print(f"  {icon} {name}{extra}")
    if not cond:
        FAILS.append(name)


# ── 1. get_moex_data.py --json: кэш (без сети) ────────────────────────────────
# пишем файл кэша вручную — get_moex_data.py увидит его и выйдет до сети
TICKER = "SBER"
today  = date.today().strftime("%Y%m%d")
cache_dir = "price_cache"
cache_file = os.path.join(cache_dir, f"{TICKER}_{today}.json")
backup_needed = os.path.exists(cache_file)
if backup_needed:
    shutil.copy2(cache_file, cache_file + ".bak")

# формат moex/price_cache.py: JSON-словарь {"ticker": ..., "price": ..., "date": ...}
with open(cache_file, "w", encoding="utf-8") as f:
    json.dump({"ticker": TICKER, "price": 285.5, "date": str(date.today())}, f)

r = subprocess.run(
    [sys.executable, "get_moex_data.py", "--json", TICKER],
    capture_output=True, text=True, encoding="utf-8", timeout=20
)
check("get_moex_data.py --json exit 0 (кэш)", r.returncode == 0,
      f"returncode={r.returncode} stderr={r.stderr[:100]}")

try:
    data = json.loads(r.stdout)
except json.JSONDecodeError as e:
    check("stdout — валидный JSON", False, f"{e}: {r.stdout[:200]!r}")
    data = {}

check("JSON: ключ 'ticker'",    data.get("ticker") == TICKER,  str(data))
check("JSON: ключ 'price'",     data.get("price")  == 285.5,    str(data))
check("JSON: ключ 'source'",    data.get("source") is not None, str(data))
check("JSON: ключ 'cached'",    data.get("cached") is True,     str(data))

# ── 2. get_moex_data.py (без --json): человекочитаемый режим сохранён ──────────
r2 = subprocess.run(
    [sys.executable, "get_moex_data.py", TICKER],
    capture_output=True, text=True, encoding="utf-8", timeout=20
)
check("human-readable: exit 0 (кэш)", r2.returncode == 0)
check("human-readable: 'Текущая цена:' в stdout",
      "Текущая цена:" in r2.stdout, r2.stdout[:80])

# ── 3. lib/prices.py fetch_price: структурный разбор кэша (без subprocess) ─────
from lib import config, metrics, prices  # noqa: E402

# metrics init
metrics._counters.clear()

# get_cached_price вернёт 285.5 — fetch_price должен вернуть float без subprocess
from unittest.mock import patch  # noqa: E402

import moex.price_cache as mpc  # noqa: E402
orig_get = mpc.get_cached_price

def fake_get(t):
    if t == TICKER:
        return 285.5
    return orig_get(t)

mpc.get_cached_price = fake_get
p = prices.fetch_price(TICKER)
check("lib/prices.py: cache hit → float", p == 285.5, repr(p))
mpc.get_cached_price = orig_get

# ── 4. TimeoutExpired перехватывается в lib/prices.py ─────────────────────────
def fake_run_timeout(*args, **kwargs):
    raise subprocess.TimeoutExpired(cmd="get_moex_data.py", timeout=180)

# убираем кэш, чтобы fetch_price дошёл до subprocess.run
orig_get2 = mpc.get_cached_price
mpc.get_cached_price = lambda t: None

orig_run = subprocess.run
try:
    subprocess.run = fake_run_timeout
    metrics._counters.clear()
    p2 = prices.fetch_price("UNKNOWN")
    check("lib/prices.py: TimeoutExpired → None (не падает)",
          p2 is None, repr(p2))
    check("lib/prices.py: TimeoutExpired → метрика price_failures",
          metrics._counters.get("price_failures", 0) == 1,
          str(metrics._counters))
finally:
    subprocess.run = orig_run
    mpc.get_cached_price = orig_get2

# ── 5. check_signal.py fetch_price: TimeoutExpired ────────────────────────────
# импорт через importlib, чтобы не выполнять run()
import importlib.util as ilu  # noqa: E402
spec = ilu.spec_from_file_location("check_signal", "check_signal.py")
cs = ilu.module_from_spec(spec)
spec.loader.exec_module(cs)

try:
    subprocess.run = fake_run_timeout
    p3 = cs.fetch_price("UNKNOWN")
    check("check_signal.py: TimeoutExpired → None (не падает)",
          p3 is None, repr(p3))
finally:
    subprocess.run = orig_run

# ── 6. check_signal.py fetch_price: --json из кэша ────────────────────────────
p4 = cs.fetch_price(TICKER)
check("check_signal.py: cache JSON → float", p4 == 285.5, repr(p4))

# ── cleanup ───────────────────────────────────────────────────────────────────
os.remove(cache_file)
if backup_needed:
    shutil.move(cache_file + ".bak", cache_file)

shutil.rmtree(TEST_DIR, ignore_errors=True)
print("ОШИБОК:", len(FAILS))
sys.exit(1 if FAILS else 0)
