"""Регресс Фаза 3: финальный этап (4 вывода) офлайн.

run_final_phase оркестрирует: run_targets_stage (таргеты+сбор пробитых стопов),
HTML купонов (coupon_chart), интересные бонды (bond_coupons), список к продаже.
Всё сетевое/файловое (TARGETS, MOEX, кэш купонов) подменено — сеть и боевые файлы
не трогаем. Проверка: четыре секции printed, продажный список из breached, бонды из
working.json обогащены.

Запуск: python tests/test_final_phase.py
"""
import io
import json
import os
import shutil
import sys
import tempfile
from datetime import date, timedelta

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

from lib import (bond_coupons, config, coupon_chart, interesting_bonds,  # noqa: E402
                 metrics, stages, working)

tmp = tempfile.mkdtemp(prefix="final_test_")
config.WORKING_FILE = os.path.join(tmp, "working.json")
config.LOCK_FILE = os.path.join(tmp, "working.json.lock")
config.METRICS_FILE = os.path.join(tmp, "metrics.json")
# 🔴 БОЕВЫЕ ФАЙЛЫ НЕ ТРОГАЕМ: шаг «ISIN → interesting_bonds.md» пишет в tracked
# interesting_bonds.md и в служебную память temp/interesting_bonds_*.txt — без
# подмены офлайн-тест грязнит репозиторий и портит память о ручных правках
interesting_bonds.MD_FILE = os.path.join(tmp, "interesting_bonds.md")
interesting_bonds.SKIPPED_FILE = os.path.join(tmp, "skipped.md")
interesting_bonds.IGNORED_FILE = os.path.join(tmp, "ignored.txt")
interesting_bonds.LASTWRITTEN_FILE = os.path.join(tmp, "last.txt")
metrics._counters.clear()

FAILS = []

# Даты купонов берутся ОТ СЕГОДНЯ: с захардкоженной «2026-10-01» тест протухал
# молча — стоило календарю перейти через неё, как «ближайшая выплата» становилась
# следующей по периоду датой, и офлайн-сьют краснел по причине, не связанной с кодом.
NEXT_COUPON = (date.today() + timedelta(days=30)).isoformat()


def check(name, cond, detail=""):
    icon = "✓" if cond else "✗"
    extra = f"   [{detail}]" if detail and not cond else ""
    print(f"  {icon} {name}{extra}")
    if not cond:
        FAILS.append(name)


# состояние: один незакрытый сигнал + одно упоминание облигации
working.commit(5001, "2026-09-20", {"signals": [{"name": "Газпром", "ticker": "GAZP",
                                                 "target": 120, "direction": "long"}],
                                    "bonds": []}, "export")
working.commit(5002, "2026-09-20", {"signals": [],
                                    "bonds": [{"name": "ОФЗ 26212", "isin": "",
                                               "coupon_note": "купон 12%"}]}, "export")

# ── подмены сетевого/файлового слоя ──────────────────────────────────────────
SELL = [{"ticker": "GAZP", "name": "Газпром", "price": 94.0,
        "breached": [95.0], "sid": "5001-1"}]


def fake_targets(sell_out=None):
    if sell_out is not None:
        sell_out.extend(SELL)
    return SELL


stages.run_targets_stage = fake_targets

chart_path = os.path.join(tmp, "coupons_chart.html")
coupon_chart.collect_payments = lambda months=12: (
    [{"date": NEXT_COUPON, "name": "ОФЗ 26212", "isin": "RU000A",
      "amount": 50.0, "kind": "купон"}], [])
coupon_chart.write_html = lambda events, months, out_path=None: open(
    chart_path, "w", encoding="utf-8").close() or chart_path

# интересные бонды: справочник/купоны без сети
bond_coupons.load_bond_map = lambda: {"SU26212": {"shortname": "ОФЗ 26212", "isin": "RU000A"}}
bond_coupons.load_coupon_cache = lambda: {}
bond_coupons.save_coupon_cache = lambda cache: None
bond_coupons.fetch_bond_coupon = lambda secid, cache: {
    "SECID": "SU26212", "SHORTNAME": "ОФЗ 26212", "ISIN": "RU000A",
    "COUPONVALUE": 30.0, "NEXTCOUPON": NEXT_COUPON, "COUPONPERIOD": 182,
    "MATDATE": "2039-05-11", "FACEVALUE": 1000.0}

# ── прогон финала, перехват stdout ───────────────────────────────────────────
buf = io.StringIO()
_stdout, sys.stdout = sys.stdout, buf
try:
    stages.run_final_phase()
finally:
    sys.stdout = _stdout
out = buf.getvalue()
print(out)

check("секция ФИНАЛ", "ФИНАЛ" in out)
check("секция Акции к продаже", "Акции к продаже" in out)
check("продажный список содержит Газпром (пробитый стоп)", "Газпром (GAZP)" in out)
check("секция Интересные бонды", "Интересные бонды" in out)
check("бонг обогащён SECID из MOEX", "SU26212" in out, out)
check("бонг обогащён ISIN из MOEX", "RU000A" in out)
check("ближайшая выплата посчитана", NEXT_COUPON in out, out)
check("HTML купонов записан функцией coupon_chart", os.path.exists(chart_path))

shutil.rmtree(tmp, ignore_errors=True)
print("\nОШИБОК:", len(FAILS))
sys.exit(1 if FAILS else 0)
