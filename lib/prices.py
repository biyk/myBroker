"""Получение цен: кэш price_cache/ -> get_moex_data.py (5 источников, свой лок).
Вызовы строго последовательные — параллельные запросы = бан MOEX.
Свежесть кэша = «сегодняшний» день в имени файла (TTL 1 день), поэтому
файлы за прошлые даты — мусор: они только путают, для них есть prune_cache()."""
import json
import os
import re
import subprocess
import sys
from datetime import date, timedelta

from . import config, metrics

CACHE_NAME_RE = re.compile(r"^(?P<ticker>[^_]+)_(?P<day>\d{8})\.json$")


def fetch_price(ticker):
    """Кэш или живая цена. §4.2: структурный JSON вместо парсинга stdout
    по подстроке; `TimeoutExpired` перехвачен явно."""
    from lib.moex.price_cache import get_cached_price
    cached = get_cached_price(ticker)
    if cached is not None:
        metrics.inc("prices_cache_hits")
        return float(cached)
    metrics.inc("prices_fetched")
    try:
        r = subprocess.run([sys.executable, "-m", "lib.get_moex_data", "--json", ticker],
                           capture_output=True, text=True, encoding="utf-8",
                           cwd=config.ROOT, timeout=180)
    except subprocess.TimeoutExpired:
        metrics.inc("price_failures")
        print(f"      get_moex_data.py: таймаут 180с для {ticker}", flush=True)
        return None
    try:
        data = json.loads(r.stdout)
        price = data.get("price")
        if price is not None:
            return float(price)
    except (json.JSONDecodeError, KeyError, TypeError, ValueError):
        pass
    metrics.inc("price_failures")
    return None


def prune_cache(keep_days=1, verbose=True):
    """Удаляет из price_cache/ файлы кэша цен старше `keep_days` дней.
    keep_days=1 — оставлять только сегодняшние (совпадает с TTL кэша).
    Возвращает список удалённых имён."""
    if not os.path.isdir(config.PRICE_CACHE_DIR):
        return []
    try:
        limit = date.today() - timedelta(days=keep_days - 1)
    except Exception:
        limit = date.today()
    removed = []
    for name in sorted(os.listdir(config.PRICE_CACHE_DIR)):
        m = CACHE_NAME_RE.match(name)
        if not m:
            continue                      # .lock и прочие служебные не трогаем
        d = m.group("day")
        try:
            file_day = date(int(d[0:4]), int(d[4:6]), int(d[6:8]))
        except ValueError:
            removed.append(name)          # дата в имени битая — точно мусор
            try:
                os.remove(os.path.join(config.PRICE_CACHE_DIR, name))
            except OSError:
                pass
            continue
        if file_day < limit:
            removed.append(name)
            metrics.inc("price_cache_pruned")
            try:
                os.remove(os.path.join(config.PRICE_CACHE_DIR, name))
            except OSError as e:
                metrics.inc("price_cache_prune_errors")
                if verbose:
                    print(f"      не удалось удалить {name}: {e}", flush=True)
    if verbose and removed:
        print(f"price_cache: удалено устаревших файлов {len(removed)} (старше {limit:%Y-%m-%d})", flush=True)
    return removed
