"""Проверка lib/prices.prune_cache на временной папке (боевой price_cache не трогает)."""
import io
import os
import sys
import tempfile
from datetime import date, timedelta

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from lib import config, prices  # noqa: E402

today = date.today()
d0 = today.strftime("%Y%m%d")
d1 = (today - timedelta(days=1)).strftime("%Y%m%d")
d30 = (today - timedelta(days=30)).strftime("%Y%m%d")

tmp = tempfile.mkdtemp(prefix="price_cache_test_")
files = [f"SBER_{d0}.json", f"GAZP_{d1}.json", f"LKOH_{d30}.json",
         "SBER_broken.json", ".lock", f"MTLR-п_{d1}.json"]
for name in files:
    with open(os.path.join(tmp, name), "w") as f:
        f.write("{}")

prices.config.PRICE_CACHE_DIR = tmp          # модуль читаёт путь из config
config.PRICE_CACHE_DIR = tmp
removed = prices.prune_cache(keep_days=1)
left = sorted(os.listdir(tmp))

print("удалено:", removed)
print("осталось:", left)
expect_removed = {f"GAZP_{d1}.json", f"LKOH_{d30}.json", f"MTLR-п_{d1}.json"}
ok = set(removed) == expect_removed and left == [".lock", f"SBER_{d0}.json", "SBER_broken.json"]
print("РЕЗУЛЬТАТ:", "OK" if ok else "РАСХОЖДЕНИЕ")
if not ok:
    print("  ожидалось удалёнными:", sorted(expect_removed))
    print("  ожидалось оставшимися:", sorted([".lock", "SBER_broken.json", f"SBER_{d0}.json"]))

prices.config.PRICE_CACHE_DIR = os.path.join(ROOT, "price_cache")
config.PRICE_CACHE_DIR = os.path.join(ROOT, "price_cache")
