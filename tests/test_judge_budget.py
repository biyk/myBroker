# -*- coding: utf-8 -*-
"""Регресс настенных бюджетов: фазы прогона не имеют права жевать время без потолка.

Зачем (замер 13.10, logs/run_20261013_162933): сообщение 2912 висело в фазе «судья»
668с и не собиралось заканчиваться, а при MAX_AGENTS=2 это половина производства.
Попытки (JUDGE_MAX_ATTEMPTS, MAX_LM_ATTEMPTS) от этого НЕ защищают: это потолок
ПОПЫТОК, а не времени, а одна попытка = удары в OmniRouter по OMNI_READ_TIMEOUT +
фолбэк на LM Studio по LM_TOTAL_BUDGET. Потолок времени даёт вызывающая фаза
(JUDGE_BUDGET_SEC, AGENT_BUDGET_SEC), и text_chat/omni_chat/llm_chat умеют в него
укладываться.

Тест полностью офлайновый: ни одного сетевого обращения, все серверы подменены.

🔴 СОСТОЯНИЕ 22.10: владельцем выключено ВСЕ настенные бюджеты фаз (=0 по умолчанию в
`lib/config.py` и в `.env`) — LM Studio остался единственным источником рассуждений, и
ограничивать его по времени означает самим терять сигналы. Механика бюджетов НЕ удалена
(она нужна, если вернётся молчащий OmniRouter), поэтому тест проверяет ОБА режима: он сам
вешает на config нужные значения и не зависит от того, что лежит в `.env`.
    python tests/test_judge_budget.py
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lib import agent, config, llm, metrics   # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(f"  [{'OK ' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    if not ok:
        FAILS.append(name)


# 🔴 ПРОДАКШН-СОСТОЯНИЕ (22.10): фазы живут без настенного бюджета. Проверка стоит здесь,
# а не внутри секций: секции сами вешают числа на config, поэтому «выключено по умолчанию»
# надо подтвердить ДО того, как они начнут менять конфиг.
print("\n=== 0. production: бюджеты фаз выключены по умолчанию (=0)")
for _k in ("JUDGE_BUDGET_SEC", "AGENT_BUDGET_SEC", "BONDS_BUDGET_SEC", "MESSAGE_BUDGET_SEC"):
    check(f"config.{_k} == 0 (решение владельца 22.10)",
          getattr(config, _k) == 0, f"{getattr(config, _k)!r} — вернуть числом в .env")
# процесс-защита обязана остаться: без неё один зависший удар в LM = вечный глобальный лок
check("LM_TOTAL_BUDGET остался включён (обрыв одного удара в LM)",
      config.LM_TOTAL_BUDGET > 0, f"{config.LM_TOTAL_BUDGET}с")
check("LM_QUEUE_TIMEOUT остался включён (очередь за глобальным локом)",
      config.LM_QUEUE_TIMEOUT > 0, f"{config.LM_QUEUE_TIMEOUT}с")


# Кэш судьи/агента — в песочницу, чтобы повторный запуск не получил hit из прошлого раза
# (тогда заглушка не вызывается, и проверять было бы нечего).
SANDBOX = os.path.join(config.TEMP_DIR, f"budget_test_{os.getpid()}")
os.makedirs(SANDBOX, exist_ok=True)
real_raw_dir = config.AGENT_RAW_DIR
config.AGENT_RAW_DIR = SANDBOX

AGENT_OUT = {"signals": [{"name": "Интер РАО", "ticker": "IRAO", "target": 2.7144,
                          "target_pct": 8.1, "direction": "long", "stop": 2.3061,
                          "horizon": "3-4 недели", "dividend": None, "quote": "2,7144 руб."}],
             "bonds": []}


def _clean_cache():
    for f in os.listdir(SANDBOX):
        if f.endswith(".json"):
            os.remove(os.path.join(SANDBOX, f))


class Resp:
    """Замена requests.Response для Omni (не стрим, один JSON целиком)."""
    status_code = 200

    def __init__(self, text):
        self.text = text

    def json(self):
        return {"choices": [{"message": {"content": self.text}}], "usage": {}}


# ───────────────────────────────────────────── 1. судья упирается в свой бюджет
print("\n=== 1. бюджет судьи обрывает попытки, а не ждёт их все ===")
_clean_cache()
calls = {"n": 0, "kwargs": []}
old = (config.JUDGE_BUDGET_SEC, config.JUDGE_MAX_ATTEMPTS)
config.JUDGE_BUDGET_SEC = 1          # секунда на весь вердикт
config.JUDGE_MAX_ATTEMPTS = 50       # потолок попыток заведомо больше, чем успеет пройти
# ПОТОЛОК в проверяющих строках берём отсюда, а НЕ из config.JUDGE_MAX_ATTEMPTS: к моменту
# проверок config уже восстановлен (2), и сравнение «10 < 2» печатало бы «10 из 2» как падение
CEILING = config.JUDGE_MAX_ATTEMPTS  # после restore config станет другим — берём значение здесь


def slow_failing_text_chat(content, **kw):
    calls["n"] += 1
    calls["kwargs"].append(kw)
    time.sleep(0.1)
    raise RuntimeError("Router molchit (zaglushka)")


real_text_chat = llm.text_chat
llm.text_chat = slow_failing_text_chat
before_budget = metrics.get("judge_budget_exhausted")
t0 = time.perf_counter()
try:
    verified, final, problems = agent.judge_extraction(
        "Интер РАО, таргет 2,7144 руб. [budget1]", "", AGENT_OUT)
finally:
    llm.text_chat = real_text_chat
dt = time.perf_counter() - t0
config.JUDGE_BUDGET_SEC, config.JUDGE_MAX_ATTEMPTS = old

check("вердикт снят как «не проверено» (в TARGETS такое не уходит)", verified is False,
      f"verified={verified}")
check("проблемы судьи называют бюджет, а не «плохие данные»",
      any("бюджет" in p for p in problems), str(problems)[:200])
check("попыток потрачено МЕНЬШЕ потолка (время, а не счётчик, решило)",
      0 < calls["n"] < CEILING, f"{calls['n']} из {CEILING}")
check("судья уложился в бюджет, а не жевал минуты", dt < 3.0, f"{dt:.2f}с")
check("метрика judge_budget_exhausted +1",
      metrics.get("judge_budget_exhausted") == before_budget + 1,
      str(metrics.get("judge_budget_exhausted")))
check("бюджет реально доехал до text_chat (budget_sec — число)",
      all(k.get("budget_sec") is not None for k in calls["kwargs"]),
      str([k.get("budget_sec") for k in calls["kwargs"]][:3]))
check("остаток бюджета от попытки к попытке НЕ растёт",
      all(b <= a for a, b in zip([k["budget_sec"] for k in calls["kwargs"]],
                                 [k["budget_sec"] for k in calls["kwargs"]][1:])),
      str([round(k["budget_sec"], 3) for k in calls["kwargs"]][:4]))

# ──────────────────────────── 2. выключенный бюджет = старое поведение, без тишины
print("\n=== 2. JUDGE_BUDGET_SEC=0 — бюджет выключен, старое поведение ===")
_clean_cache()
calls["n"] = 0
calls["kwargs"] = []
config.JUDGE_BUDGET_SEC = 0
config.JUDGE_MAX_ATTEMPTS = 3
real_text_chat = llm.text_chat
llm.text_chat = slow_failing_text_chat
before_budget = metrics.get("judge_budget_exhausted")
try:
    verified, final, problems = agent.judge_extraction(
        "Интер РАО [budget2]", "", AGENT_OUT)
finally:
    llm.text_chat = real_text_chat
config.JUDGE_BUDGET_SEC = old[0]
config.JUDGE_MAX_ATTEMPTS = old[1]

check("без бюджета отработали ровно потолок попыток", calls["n"] == 3, str(calls["n"]))
check("budget_sec не передавался (None = ждём сколько надо)",
      all(k.get("budget_sec") is None for k in calls["kwargs"]), str(calls["kwargs"][:1]))
check("judge_budget_exhausted НЕ подрос",
      metrics.get("judge_budget_exhausted") == before_budget,
      str(metrics.get("judge_budget_exhausted")))

# ──────────────────────────────────── 3. живой быстрый судья не задет ни один гейт
print("\n=== 3. здоровый судья: бюджет не мешает вердикту ===")
_clean_cache()
config.AGENT_RAW_DIR = SANDBOX


def healthy_text_chat(content, **kw):
    return json.dumps({"verified": True, "problems": [], "corrected": {}})


real_text_chat = llm.text_chat
llm.text_chat = healthy_text_chat
try:
    verified, final, problems = agent.judge_extraction(
        "Интер РАО [budget3]", "", AGENT_OUT)
finally:
    llm.text_chat = real_text_chat

check("быстрый судья дал verified=true и с включённым бюджетом, и без него", verified is True,
      f"verified={verified} problems={problems}")
check("его ответ — тот же dict агента (правок не было)", final == AGENT_OUT)

# ─────────────────────────────── 4. text_chat: без времени фолбэк на LM не начинается
print("\n=== 4. text_chat не гонит фолбэк на LM, когда время вышло ===")
real_backend, real_key = config.TEXT_BACKEND, config.OMNI_KEY
config.TEXT_BACKEND, config.OMNI_KEY = "omni", "test-key"
llm.omni_reset()
real_post, real_llm_chat = llm.requests.post, llm.llm_chat
lm_calls = {"n": 0}


def boom_post(*a, **kw):
    time.sleep(0.05)
    raise RuntimeError("ReadTimeout (zaglushka)")


def counting_llm_chat(content, **kw):
    lm_calls["n"] += 1
    return "локальная модель ответила"


llm.requests.post = boom_post
llm.llm_chat = counting_llm_chat
before_exhausted = metrics.get("text_budget_exhausted")
err4 = None
try:
    llm.text_chat("промпт", budget_sec=0.2)
except Exception as e:
    err4 = f"{type(e).__name__}: {e}"
finally:
    llm.requests.post, llm.llm_chat = real_post, real_llm_chat
    config.TEXT_BACKEND, config.OMNI_KEY = real_backend, real_key

check("вызов упал с внятной причиной про бюджет", err4 and "бюджет" in err4.lower(), str(err4))
check("на LM Studio не пошло: удар туда стоит десятки секунд, остатка нет",
      lm_calls["n"] == 0, f"вызовов llm_chat: {lm_calls['n']}")
check("метрика text_budget_exhausted +1",
      metrics.get("text_budget_exhausted") == before_exhausted + 1,
      str(metrics.get("text_budget_exhausted")))
check("отметка «ответ снят локальной моделью» НЕ проставлена (LM ничего не отвечал)",
      llm.last_text_backend() != "lm", str(llm.last_text_backend()))

# ─────────────────── 5. omni_chat: бюджет обрывает удары и НЕ плодит отказ за отказом
print("\n=== 5. omni_chat укладывается в бюджет и считает ОДИН отказ на вызов ===")
real_key = config.OMNI_KEY
config.OMNI_KEY = "test-key"
llm.omni_reset()
real_post = llm.requests.post
strikes = {"n": 0}


def counting_boom(*a, **kw):
    strikes["n"] += 1
    time.sleep(0.05)
    raise RuntimeError("ReadTimeout (zaglushka)")


llm.requests.post = counting_boom
err5 = None
t0 = time.perf_counter()
try:
    llm.omni_chat("промпт", attempts=20, budget_sec=0.4)
except Exception as e:
    err5 = f"{type(e).__name__}: {e}"
finally:
    llm.requests.post = real_post
    st = llm.omni_breaker_state()
    llm.omni_reset()
dt5 = time.perf_counter() - t0
config.OMNI_KEY = real_key

check("ударов сделано меньше потолка (бюджет решил, а не 20 попыток)",
      0 < strikes["n"] < 20, f"{strikes['n']} из 20")
check("ошибка называет бюджет вызова", err5 and "бюджет" in err5.lower(), str(err5))
check("вызов уложился в бюджет + погрешность", dt5 < 1.5, f"{dt5:.2f}с")
check("автомат посчитал ОДИН отказ на весь вызов, а не по отказу на удар",
      st["fail_streak"] == 1, f"fail_streak={st['fail_streak']}")
check("метрика omni_budget_aborts подросла", metrics.get("omni_budget_aborts") >= 1,
      str(metrics.get("omni_budget_aborts")))

# ─────────────────────── 6. llm_chat: бюджет фазы короче бюджета зрения — победил фаза
print("\n=== 6. llm_chat(budget=...): бюджет фазы короче бюджета зрения ===")
real_post = llm.requests.post
old_budget, old_attempts, old_pause, old_reload = (
    config.LM_TOTAL_BUDGET, config.LM_ATTEMPTS, config.LM_RETRY_PAUSE, config.LM_RELOAD_PAUSE)
config.LM_TOTAL_BUDGET, config.LM_ATTEMPTS = 900, 5
# обе паузы в ноль: иначе «заглушка похожа на сервер, грузящий модель» и LM_RELOAD_PAUSE=20с
# оборвала бы цикл на первой же попытке — проверка «дошёл ли бюджет до конца» стала бы
# проверкой паузы
config.LM_RETRY_PAUSE = config.LM_RELOAD_PAUSE = 0
lm_strikes = {"n": 0}


def slow_lm_post(*a, **kw):
    lm_strikes["n"] += 1
    time.sleep(0.2)
    raise RuntimeError("ReadTimeout (zaglushka LM)")


llm.requests.post = slow_lm_post
err6 = None
try:
    llm._llm_chat_locked("промпт", 100, 0.1, budget=0.5)
except Exception as e:
    err6 = f"{type(e).__name__}: {e}"
finally:
    llm.requests.post = real_post
config.LM_TOTAL_BUDGET, config.LM_ATTEMPTS, config.LM_RETRY_PAUSE, config.LM_RELOAD_PAUSE = (
    old_budget, old_attempts, old_pause, old_reload)

check("мало ударов: короткий бюджет фазы оборвал попытки", 0 < lm_strikes["n"] < 5,
      f"{lm_strikes['n']} из 5")
check("причина называет бюджет вызывающей фазы, а не 900с зрения",
      err6 and "вызывающей фазы" in err6 and "LM_TOTAL_BUDGET=900" in err6, str(err6))

# ───────────────── 7. смена модели на LM Studio перестаёт быть немым разворотом
print("\n=== 7. предупреждение о смене модели (цена второй модели на одном сервере) ===")
real_post = llm.requests.post
sse = [b"data: " + json.dumps({"choices": [{"delta": {"content": "ok"}}]}).encode()
       + b"\n", b"data: [DONE]\n"]


class FakeStream:
    status_code = 200
    headers = {"Content-Type": "text/event-stream"}

    def iter_lines(self):
        return iter(sse)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def close(self):
        pass


llm.requests.post = lambda *a, **kw: FakeStream()
# 🔴 «ПРОСТОЙ» НАЧИНАЕМ ЧИСТЫМИ: секция 6 уже гоняла MODEL_PRIMARY, и без сброса
# первый вызов на model-A был бы честным переключением, а не первым ударом после простоя
llm._lm_last_model = None
before_switch = metrics.get("lm_model_switches")
try:
    llm._llm_chat_locked("промпт", 100, 0.1, model="model-A")
    mid = metrics.get("lm_model_switches")
    llm._llm_chat_locked("промпт", 100, 0.1, model="model-A")     # та же модель
    after_same = metrics.get("lm_model_switches")
    llm._llm_chat_locked("промпт", 100, 0.1, model="model-B")     # другая — переключение
    after_diff = metrics.get("lm_model_switches")
finally:
    llm.requests.post = real_post
    llm._lm_last_model = None

check("первый вызов после простоя не считается переключением", mid == before_switch,
      f"{before_switch} -> {mid}")
check("та же модель подряд НЕ плодит предупреждение", after_same == mid,
      f"{mid} -> {after_same}")
check("другая модель = lm_model_switches +1", after_diff == mid + 1,
      f"{mid} -> {after_diff}")

# ─────────────── 8. bond-ветка: свой бюджет включается только числом, при 0 — его нет
print("\n=== 8. облигации: бюджет по умолчанию выключен, на обрывке ISIN не теряются ===")
real_text_chat = llm.text_chat
seen_kw = {}


def spy_bonds_text_chat(content, **kw):
    seen_kw.update(kw)
    raise RuntimeError("бюджет текстового вызова 120с исчерпан (zaglushka)")


# 🔴 ЗНАЧЕНИЕ ВЕШАЕМ НА СЕБЯ, а не читаем из config: продакшн-дефолт 22.10 = 0
# («бюджетов фаз нет»), и сравнение `budget_sec == config.BONDS_BUDGET_SEC` при 0 дало бы
# `None == 0` → падение теста, ничего не проверяющее. Тест обязан покрыть ОБА режима.
old_bonds_budget = config.BONDS_BUDGET_SEC
config.BONDS_BUDGET_SEC = 120
llm.text_chat = spy_bonds_text_chat
before_bond = metrics.get("bond_budget_aborts")
try:
    bonds = agent.extract_bonds("Облигация ru001234ab56, купон 12")
finally:
    llm.text_chat = real_text_chat

check("bond-вызов идёт со своим настенным бюджетом, когда тот задан числом",
      seen_kw.get("budget_sec") == config.BONDS_BUDGET_SEC,
      f"{seen_kw.get('budget_sec')} против BONDS_BUDGET_SEC={config.BONDS_BUDGET_SEC}")
check("на обрывке ISIN из regex не теряются (только названия)",
      [b["isin"] for b in bonds] == ["RU001234AB56"], str(bonds))
check("метрика bond_budget_aborts +1: «время вышло» отличается от «бэкенд молчит»",
      metrics.get("bond_budget_aborts") == before_bond + 1,
      str(metrics.get("bond_budget_aborts")))

# 🔴 режим 22.10: BONDS_BUDGET_SEC=0 → в text_chat уходит None, а не ноль (ноль означал бы
# «время уже вышло, не начинаем»), и метрика обрыва по бюджету не растёт вовсе
seen_kw.clear()


def spy_bonds_no_budget(content, **kw):
    seen_kw.update(kw)
    raise RuntimeError("LM molchit (zaglushka)")


config.BONDS_BUDGET_SEC = 0
llm.text_chat = spy_bonds_no_budget
before_bond = metrics.get("bond_budget_aborts")
try:
    bonds_off = agent.extract_bonds("Облигация ru001234ab56, купон 12")
finally:
    llm.text_chat = real_text_chat
    config.BONDS_BUDGET_SEC = old_bonds_budget

check("при BONDS_BUDGET_SEC=0 бюджет НЕ передаётся (None = ждём сколько надо)",
      seen_kw.get("budget_sec") is None, str(seen_kw.get("budget_sec")))
check("метрика bond_budget_aborts НЕ подросла (обрезки по времени не было)",
      metrics.get("bond_budget_aborts") == before_bond,
      str(metrics.get("bond_budget_aborts")))
check("без бюджета ISIN всё равно собран",
      [b["isin"] for b in bonds_off] == ["RU001234AB56"], str(bonds_off))

config.AGENT_RAW_DIR = real_raw_dir
for f in os.listdir(SANDBOX):
    os.remove(os.path.join(SANDBOX, f))
os.rmdir(SANDBOX)

print("\nОШИБОК:", len(FAILS))
for name in FAILS:
    print("  ✗", name)
sys.exit(1 if FAILS else 0)
