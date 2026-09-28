"""Регресс на §2.3: тип акции (обычка/преф) должен различаться на всех путях резолва."""
import io
import os
import sys

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from lib import tickers  # noqa: E402

CASES = [
    # (имя, тикер-подозрение от модели, ожидали)
    ("Сбербанк-п", "", "SBERP"),
    ("Сбербанк преф", "", "SBERP"),
    ("Сбербанк", "", "SBER"),
    ("Сбербанк ао", "", "SBER"),
    # модель прислала обычный код, но в имени прямо «-п» — имя сильнее
    ("Сбербанк-п", "SBER", "SBERP"),
    ("Мечел-п", "", "MTLRP"),
    ("Мечел ао", "", "MTLR"),
    ("Мечел", "", "MTLR"),
    ("Татнфт 3ап", "", "TATNP"),
    ("Татнфт 3ао", "", "TATN"),
    ("Ростел -ап", "", "RTKMP"),
    ("Ростелеком", "", "RTKM"),
    ("Сургнфгз-п", "", "SNGSP"),
    ("Транснефть-п", "", "TRNFP"),
    # LSNG/LSNGP имеют ОДНО И ТО ЖЕ имя в справочнике — различить нельзя, это
    # отдельный баг данных (см. problems.md §2.3), ожидаем здесь ровно LSNG (первый
    # в словаре), а не тихого выбора вслепую
    ("РСетиЛЭ", "", "LSNG"),
]

bad = 0
for name, ticker, expect in CASES:
    got, reason = tickers.resolve_verbose(name, ticker)
    ok = "✓" if got == expect else "✗"
    if got != expect:
        bad += 1
    print(f"  {ok} name={name!r:22} ticker={ticker!r:6} -> {got!r:8} "
          f"({reason:8}) ожидалось {expect!r}")
print("ОШИБОК:", bad)
sys.exit(1 if bad else 0)
