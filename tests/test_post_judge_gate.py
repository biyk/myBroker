"""Программный гейт после судьи (stages._post_judge_gate) — регресс на боевых данных
кейса msg 2922 (14.10, дайджест Финам «Инсайты за 24 часа», logs/run_20261014_155653):
1) name=«Полюс», а модель написала ticker=GMKN — имя увереннее кода, перетираем;
2) «Цена #Полюс опережает индекс сектора «Материалы» на 3.6%» — описательный процент
   превращался в таргет 1162.39 («расчёт_из_3.6%») и стоп 1009.8 — гейт обнуляет pct.
Проверка офлайн: сеть, модели и записи на диск не трогаем."""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)
sys.stdout.reconfigure(encoding="utf-8")

from lib import config, metrics, stages, tickers  # noqa: E402

config.METRICS_FILE = "temp/policy_test/metrics_gate.json"   # боевые метрики не трогать
cases = []


def check(title, cond):
    cases.append(cond)
    print(f"  {'✓' if cond else '✗'} {title}")


SEG_2922 = "🟢 Цена #Полюс опережает индекс сектора «Материалы» на 3.6%"

print("=== 1) выдуманный код: Полюс + GMKN → PLZL ===")
sig = {"name": "Полюс", "ticker": "GMKN", "target": None, "target_pct": None,
       "stop": None, "direction": "neutral", "quote": ""}
why = stages._recheck_ticker(sig)
check("код перетёрт на PLZL", sig["ticker"] == "PLZL" and why is not None)

print("\n=== 2) описательный процент из источника — обнуляется ===")
sig = {"sid": "2922-6", "name": "#Полюс", "ticker": "PLZL", "target": None,
       "target_pct": 3.6, "stop": None, "direction": "long",
       "quote": "Цена опережает индекс сектора «Материалы»"}
why = stages._drop_descriptive_pct(sig, SEG_2922)
check("target_pct обнулён и есть объяснение", sig["target_pct"] is None and why)

print("\n=== 3) боевая идея 2923 (цель+стоп+«Потенциал идеи: 9,17%») — не трогать ===")
sig = {"sid": "2923-2", "name": "ПАО «Сбербанк России» ао", "ticker": "SBER",
       "target": 312.12, "target_pct": 9.17, "stop": 270.64, "direction": "long",
       "quote": "Цель: 312,12 руб."}
why = stages._drop_descriptive_pct(sig, "Цель: 312,12 руб.\nПотенциал идеи: 9,17%\n"
                                        "Стоп-приказ: 270,64 руб.")
check("не тронут (есть явные уровни)", sig["target_pct"] == 9.17 and why is None)
check("тикер не тронут (имя и код согласуются)", stages._recheck_ticker(sig) is None
      and sig["ticker"] == "SBER")

print("\n=== 4) голый, НО forward-looking процент — остаётся ===")
sig = {"sid": "x-1", "name": "Татнефть", "ticker": "", "target": None,
       "target_pct": 20, "stop": None, "direction": "long", "quote": ""}
why = stages._drop_descriptive_pct(sig, "Татнефть: может вырасти на 20% к концу года")
check("апсайд 20% сохранён", sig["target_pct"] == 20 and why is None)

print("\n=== 5) процент не найден в источнике — не выдумываем обнуление ===")
sig = {"sid": "x-2", "name": "Лукойл", "ticker": "", "target": None,
       "target_pct": 12, "stop": None, "direction": "long", "quote": ""}
why = stages._drop_descriptive_pct(sig, "Лукойл радует инвесторов")
check("без подтверждения в тексте не трогаем", sig["target_pct"] == 12 and why is None)

print("\n=== 6) target_pct «нет»/null/строка — тихий пропуск, без падения ===")
ok = True
for bad in ("нет", None, "", "не указано"):
    s = {"sid": "x-3", "name": "X", "ticker": "", "target": None, "target_pct": bad,
         "stop": None, "quote": ""}
    try:
        ok = ok and stages._drop_descriptive_pct(s, SEG_2922) is None
    except Exception:
        ok = False
check(f"мусорные значения не падают ({bad!r})", ok)

print("\n=== 7) fuzzy-догадка не имеет права перетирать явный код ===")
_orig = tickers.resolve_verbose
try:
    tickers.resolve_verbose = lambda name, t="": ("FAKE", "fuzzy")
    s = {"name": "Что-то неоднозначное", "ticker": "SBER"}
    check("fuzzy — не аргумент", stages._recheck_ticker(s) is None
          and s["ticker"] == "SBER")
finally:
    tickers.resolve_verbose = _orig

print("\n=== 8) unknown-имя с живым кодом — код остаётся ===")
s = {"name": "Волгарь", "ticker": "BAOS", "target": None}
check("нет подтверждения именем — не трогаем", stages._recheck_ticker(s) is None
      and s["ticker"] == "BAOS")

print("\n=== 9) _post_judge_gate — общий прогон по обоим дефектам сразу ===")
metrics_before_t = metrics.get("gate_ticker_fixed")
metrics_before_p = metrics.get("gate_pct_dropped")
final = {"signals": [
    {"sid": "2922-a", "name": "Полюс", "ticker": "GMKN", "target": None,
     "target_pct": 3.6, "stop": None, "direction": "long",
     "quote": "Цена опережает индекс сектора «Материалы»"},
    {"sid": "2922-b", "name": "SBER", "ticker": "SBER", "target": 312.12,
     "target_pct": 9.17, "stop": 270.64, "quote": "Цель: 312,12 руб."},
], "bonds": [{"name": "ОФЗ 29019"}]}
out = stages._post_judge_gate(2922, SEG_2922, final)
check("дефектный исправлен: PLZL + pct=null",
      out["signals"][0]["ticker"] == "PLZL" and out["signals"][0]["target_pct"] is None)
check("чистый не тронут", out["signals"][1]["ticker"] == "SBER"
      and out["signals"][1]["target_pct"] == 9.17)
check("метрики выросли ровно по разу",
      metrics.get("gate_ticker_fixed") == metrics_before_t + 1
      and metrics.get("gate_pct_dropped") == metrics_before_p + 1)

fails = [c for c in cases if not c]
print("\nОШИБОК:", len(fails))
sys.exit(1 if fails else 0)
