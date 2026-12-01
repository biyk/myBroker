"""Регресс: купоны флоатеров/ОФЗ-ПК берутся из bondization, а не пропадают.

Причина: в блоке securities MOEX у флоатеров COUPONVALUE=0, старый код
отбрасывал такие бумаги («нет купонов»). Теперь coupon_schedule() при пустом
основном расчёте идёт в /securities/<SECID>/bondization.json, а неизвестные
будущие купоны (value=None) оценивает последним известным значением и помечает
как оценку (estimated_dates).

Сеть не трогаем: fetch_bondization_coupons подменён.

Запуск: python tests/test_coupon_schedule.py
"""
import io
import sys
from datetime import date, timedelta

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")

import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from lib import bond_coupons as bc  # noqa: E402

FAILS = []


def check(name, cond, detail=""):
    print(("  ✓ " if cond else "  ✗ ") + name + (f" — {detail}" if detail else ""))
    if not cond:
        FAILS.append(name)


today = date.today()
d1 = today + timedelta(days=30)
d2 = today + timedelta(days=60)
d3 = today + timedelta(days=90)

# 1) Основной путь работает — в bondization не ходим
calls = []
bc.fetch_bondization_coupons = lambda secid: calls.append(secid) or []
info_fixed = {"COUPONVALUE": 12.5, "NEXTCOUPON": d1.isoformat(),
              "COUPONPERIOD": 30, "MATDATE": "2030-01-01", "FACEVALUE": 1000}
dates, mat, face, est = bc.coupon_schedule("SEC1", info_fixed)
check("обычная бумага считается основным путём", bool(dates), f"{len(dates)} дат")
check("bondization не вызывался для обычной бумаги", calls == [], str(calls))
check("у обычной бумаги нет оценок", est == set(), str(est))

# 2) COUPONVALUE=0 → fallback в bondization, неизвестные значения = оценка
raw = [(d1, 40.0), (d2, None), (d3, None)]
bc.fetch_bondization_coupons = lambda secid: raw
info_float = {"COUPONVALUE": 0, "NEXTCOUPON": d1.isoformat(),
              "MATDATE": "2030-01-01", "FACEVALUE": 1000}
dates, mat, face, est = bc.coupon_schedule("SEC2", info_float)
check("флоатер не пропущен", len(dates) == 3, f"{len(dates)} дат")
check("известный купон взят из расписания", dates[0][1] == 40.0, str(dates[0]))
check("неизвестный купон оценён последним известным",
      dates[1][1] == 40.0 and dates[2][1] == 40.0, str(dates[1:]))
check("оценки помечены", est == {d2, d3}, str(sorted(est)))
check("номинал и погашение из securities",
      face == 1000.0 and mat == date(2030, 1, 1), f"face={face} mat={mat}")

# 3) Расписание пустое → бумага честно пропускается, а не падает
bc.fetch_bondization_coupons = lambda secid: []
dates, mat, face, est = bc.coupon_schedule("SEC3", {"COUPONVALUE": 0})
check("нет расписания → пустой список, без исключения", dates == [], str(dates))

# 4) Оценка не выдумывается, если известных значений ещё не было
bc.fetch_bondization_coupons = lambda secid: [(d1, None), (d2, 15.0), (d3, None)]
dates, mat, face, est = bc.coupon_schedule("SEC4", {"COUPONVALUE": 0})
check("ведущее None пропущено (оценивать нечем)", [d for d, _ in dates] == [d2, d3],
      str(dates))
check("хвостовое None оценено по 15.0", dates[-1][1] == 15.0, str(dates[-1]))
check("помечена только хвостовая оценка", est == {d3}, str(sorted(est)))

print()
if FAILS:
    print(f"ОШИБОК: {len(FAILS)} -> {FAILS}")
    sys.exit(1)
print("ВСЁ ЗЕЛЕНО")
