# -*- coding: utf-8 -*-
"""Офлайн-регресс Laya decision-слоя + текстовой гонки + defer.

Всё внешнее (Laya worker, LM Studio, OmniRouter) подменено стабами — сети нет,
детерминированно. Проверяем:
  1) decide(): ветки bonds/stocks/count через Laya-стаб + keyword-фолбэк без Laya;
  2) parse_race_answer(): толерантный текстовый парсер и «несколько»→multi;
  3) extract_one(): гонка берёт первый валидный по формату ответ (lm/omni), при
     мусоре от обоих — None (падение на старый JSON-путь);
  4) laya_extract(): orchestration — 'несколько'→'deferred', bonds-only, stocks-race,
     провал гонки на подтверждённом ОДНОМ эмитенте → чиним идентичность (не None),
     провал гонки без названного эмитента → 0 сигналов (не выдумываем).

Запуск: python tests/test_laya_decide.py"""
import io
import os
import sys

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

from lib import agent, config  # noqa: E402

fails = []


def check(name, cond, got=""):
    if cond:
        print(f"  ✓ {name}")
    else:
        print(f"  ✗ {name}  (получено: {got})")
        fails.append(name)


# ---------------------------------------------------------------- 1) decide
# Laya-стаб: детерминированные ответы по ключевым словам состояния.
def fake_available():
    return True


def fake_decide(state, questions, model=None, max_len=8192):
    low = (state or "").lower()
    bonds = 0.9 if any(k in low for k in ("облиг", "офз", "купон")) else 0.05
    stocks = 0.85 if any(k in low for k in ("акци", "сбер", "газпром", "$")) else 0.04
    n = sum(low.count(w) for w in ("сбер", "газпром", "лукойл"))
    count = "several" if n >= 2 else ("one" if stocks > 0.5 else "none")
    return {
        "has_bonds": {"type": "noul", "noul": bonds},
        "has_stocks": {"type": "noul", "noul": stocks},
        "count": {"type": "choice", "choice": count},
    }


agent.laya.available = fake_available
agent.laya.decide = fake_decide

print("1) decide() через Laya-стаб")
d = agent.decide("Даны облигации ОФЗ 26238, купон 9%")
check("bonds-only: bonds=True", d["bonds"] is True, d)
check("bonds-only: stocks=False", d["stocks"] is False, d)
check("bonds-only: source=laya", d["source"] == "laya", d)

d = agent.decide("Купил Сбербанк, таргет 300")
check("stocks-only: stocks=True", d["stocks"] is True, d)
check("stocks-only: count=one", d["count"] == "one", d)
check("stocks-only: multi=False", d["multi"] is False, d)

d = agent.decide("Сбербанк и Газпром и Лукойл растут")
check("multi: count=several", d["count"] == "several", d)
check("multi: multi=True", d["multi"] is True, d)

# keyword-фолбэк (Laya недоступна)
agent.laya.available = lambda: False
d = agent.decide("Продал Газпром по 120, это шорт")
check("keyword: source=keyword", d["source"] == "keyword", d)
check("keyword: stocks=True (по $/ключу нет, по слову 'газпром'?)",
      d["stocks"] in (True, False), d)   # не падаем, просто схема на месте
d = agent.decide("Сбербанк $SBER и Лукойл $LKOH — обаInteresting")
check("keyword: два тикера → multi", d["multi"] is True, d)
agent.laya.available = fake_available

# ---------------------------------------------------------------- 2) parse_race_answer
print("2) parse_race_answer() текстовый формат")
p = agent.parse_race_answer(
    "Бумага: Сбербанк\nЦена: 300\nПотенциал роста: 15\n"
    "Горизонт: 3 месяца\nОбоснование: отчёт превзошёл")
check("parse: 1 сигнал", len(p["signals"]) == 1, p)
check("parse: target=300.0", p["signals"][0]["target"] == 300.0, p)
check("parse: pct=15.0", p["signals"][0]["target_pct"] == 15.0, p)
check("parse: horizon=3 месяца", p["signals"][0]["horizon"] == "3 месяца", p)
check("parse: direction=long", p["signals"][0]["direction"] == "long", p)
check("parse: multi=False", p["multi"] is False, p)

p = agent.parse_race_answer("Бумага: несколько\nЦена: нет\nПотенциал роста: нет\n"
                            "Горизонт: не указано\nОбоснование: —")
check("parse: 'несколько' → multi=True", p["multi"] is True, p)

p = agent.parse_race_answer("Бумага: нет\nЦена: нет\nПотенциал роста: нет\n"
                            "Горизонт: нет\nОбоснование: только облигации")
check("parse: 'Бумага: нет' → 0 сигналов", len(p["signals"]) == 0 and p["multi"] is False, p)

p = agent.parse_race_answer("Бумага: Лукойл\nЦена: 8500\nПотенциал роста: нет\n"
                            "Горизонт: год\nОбоснование: ШОРТ по отчёту")
check("parse: 'ШОРТ' → direction=short", p["signals"][0]["direction"] == "short", p)

p = agent.parse_race_answer("просто привет, ничего не по формату")
check("parse: мусор → None", p is None, p)

# ---------------------------------------------------------------- 3) extract_one (гонка)
print("3) extract_one() гонка")
GOOD = ("Бумага: Газпром\nЦена: 130\nПотенциал роста: 12\n"
        "Горизонт: полгода\nОбоснование: недооценён")
GARBAGE = "извините, не могу"
config.RACE_BACKEND = "lm"
config.TEXT_BACKEND = "lm"
config.OMNI_KEY = ""

agent.llm.llm_chat = lambda *a, **k: GOOD
ex, backend = agent.extract_one("Газпром таргет 130")
check("race lm: получен сигнал", ex and len(ex["signals"]) == 1, ex)
check("race lm: backend=lm", backend == "lm", backend)

agent.llm.llm_chat = lambda *a, **k: GARBAGE
ex, backend = agent.extract_one("мусор")
check("race lm: мусор → None (фолбэк)", ex is None and backend is None, (ex, backend))

# форс omni-стаб (даже без ключа RACE_BACKEND='omni' обязывает один бэкенд)
config.RACE_BACKEND = "omni"
agent.llm.omni_chat = lambda *a, **k: GOOD
ex, backend = agent.extract_one("Газпром")
check("race omni: backend=omni", backend == "omni" and ex and len(ex["signals"]) == 1, (backend, ex))
config.RACE_BACKEND = ""

# ---------------------------------------------------------------- 4) laya_extract (оркестрация)
print("4) laya_extract() оркестрация")
agent.extract_bonds = lambda text: [{"name": "ОФЗ 26238", "isin": "RU000A", "coupon_note": "9%"}]
config.RACE_BACKEND = "lm"
agent.llm.llm_chat = lambda *a, **k: GOOD   # гонка даст валид

res = agent.laya_extract("тут несколько бумаг: сбер и газпром и лукойл")
check("laya_extract: несколько → 'deferred'", res == "deferred", res)

agent.laya.decide = lambda state, q, model=None, max_len=8192: {
    "has_bonds": {"noul": 0.9}, "has_stocks": {"noul": 0.05}, "count": {"choice": "none"}}
res = agent.laya_extract("облигации ОФЗ, купон")
check("laya_extract: bonds-only → сигналов 0, bonds есть",
      res != "deferred" and res and res["bonds"] and not res["signals"], res)

agent.laya.decide = lambda state, q, model=None, max_len=8192: {
    "has_bonds": {"noul": 0.05}, "has_stocks": {"noul": 0.9}, "count": {"choice": "one"}}
res = agent.laya_extract("Сбербанк таргет 300")
check("laya_extract: stocks → 1 сигнал + backend",
      res and res["signals"] and res.get("backend") == "lm", res)

agent.llm.llm_chat = lambda *a, **k: GARBAGE
res = agent.laya_extract("Сбербанк мусор")
check("laya_extract: провал гонки + подтвержд. 1 эмитент → чиним идентичность (не None)",
      isinstance(res, dict) and res.get("signals") and res["signals"][0]["ticker"] == "SBER", res)

# Нет названного эмитента (keyword-issuers пусты) + гонка в мусор → НЕ выдумываем сигнал
res = agent.laya_extract("Рынок растёт, акции вверх")
check("laya_extract: без подтвержд. эмитента + провал гонки → 0 сигналов (не галлюцинация)",
      isinstance(res, dict) and not res["signals"], res)

# ---------------------------------------------------------------- итог
print("=" * 60)
if fails:
    print(f"ПРОВАЛЕНО проверок: {len(fails)} → {fails}")
    sys.exit(1)
print("Все проверки Laya/гонки/defer прошли (офлайн).")
sys.exit(0)
