"""Ручная проверка сигнала: цена MOEX -> реакция уровней в TARGETS/TARGET_<TICKER>.lua.

Правила работы с линиями больше не дублируются: «достигнутый зелёный снять и поставить
защитный красный (90% от цены для лонга, 110% для шорта)» и «при переполнении снять
края диапазона» живут в lib/targets.py (`apply_price_rules`, `_enforce_limit`) — их же
вызывает пайплайн. Здесь остаётся только то, чем ручной запуск отличается от пайплайна:
запрос живой цены (без кэша) и печать результата человеку.

Направление всегда лонг: в ручном проверении направления нет, а исторически скрипт
считал стоп именно так. Кап линий берётся из `local MAX_LINES` самого файла."""
import json
import sys
import os
import subprocess


sys.stdout.reconfigure(encoding='utf-8', errors='replace')

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from .instruments import INSTRUMENT_MAP, find_ticker
from . import fslock, targets


def fetch_price(ticker):
    """Свежая цена через `get_moex_data.py --json` — структурный ответ вместо
    парсинга stdout по подстроке (§4.2). Таймаут ловится явно."""
    try:
        result = subprocess.run(
            [sys.executable, "-m", "lib.get_moex_data", "--json", ticker],
            capture_output=True, text=True, encoding="utf-8", timeout=120
        )
    except subprocess.TimeoutExpired:
        print(f"get_moex_data.py: таймаут 120с для {ticker}", file=sys.stderr)
        return None
    try:
        data = json.loads(result.stdout)
        return float(data["price"]) if data.get("price") is not None else None
    except (json.JSONDecodeError, KeyError, TypeError, ValueError):
        return None


def run():
    if len(sys.argv) < 2:
        print("Usage: python -m lib.check_signal <НАЗВАНИЕ_ИЛИ_ТИКЕР>")
        sys.exit(1)

    query = sys.argv[1]
    ticker = find_ticker(query)

    if not ticker:
        print(f"Тикер не найден для: {query}")
        sys.exit(1)

    name = INSTRUMENT_MAP.get(ticker, ticker)
    print(f"Инструмент: {name} ({ticker})")

    price = fetch_price(ticker)
    if price is None:
        print("Не удалось получить цену")
        sys.exit(1)
    print(f"Текущая цена: {price}₽")

    target_file = os.path.join("TARGETS", f"TARGET_{ticker}.lua")
    if not os.path.exists(target_file):
        print(f"TARGET-файл не найден: {target_file}")
        sys.exit(0)

    levels = targets.levels(ticker)
    if not levels:
        print("Уровни не найдены в TARGET-файле")
        sys.exit(0)

    limit = targets.file_max_lines(ticker)
    print(f"Линий в файле: {len(levels)}, кап {limit} (берём из `local MAX_LINES` файла)")

    # вся реакция на цену — в общем модуле, ровно та же, что у пайплайна
    try:
        rules = targets.apply_price_rules(ticker, price, "long")
    except fslock.LockTimeout as e:
        # TARGETS не дождались замка: файл не тронут — значит, и «обновлён» печатать
        # нельзя, и с нулевым кодом выхода нельзя (из скрипта читают результат)
        print(f"Запись НЕ выполнена: {e}")
        sys.exit(1)

    if rules["swept"]:
        print(f"\nСнесено просроченных линий: {len(rules['swept'])} "
              f"({', '.join(str(x) for x in rules['swept'])}) — журнал с исходными строками "
              f"в TARGETS/history.log")

    for level in rules["breached"]:
        print(f"⚠️  Цена ({price}) ниже красного уровня {level}!")
    if rules["breached"]:
        print("🚨 СРОЧНО ПРОДАТЬ!")

    if rules["closed"]:
        print(f"\nЦена превысила {len(rules['closed'])} зелёных уровней:")
        for level in rules["closed"]:
            print(f"  + Уровень {level} достигнут, удаляю...")
        for level in rules["stops"]:
            print(f"  Добавлен красный уровень: {level} "
                  f"(90% от {price}, метка `-- auto sid=стоп_правило_90%`)")
        if not rules["stops"]:
            print("  Защитный красный уже есть в файле — дубликат не добавлен")
        for level, why in rules["evicted"]:
            print(f"  Превышен лимит {limit}: снят уровень {level} ({why})")
        print(f"\nФайл {target_file} обновлён")
    elif rules["swept"]:
        print(f"\nФайл {target_file} обновлён: достигнутых целей нет, вынесены только "
              f"просроченные")
    else:
        print("Изменений не требуется")


if __name__ == "__main__":
    run()
