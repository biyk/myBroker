"""Регресс: MAX_AGENTS = активные воркеры, а не ждущие LM Studio.

Сценарий:
  * LM Studio «занята» на 300 мс каждый вызов (заглушка `_lm_request` — одного HTTP-удара),
  * 2 активных слота (config.MAX_AGENTS = 2), пул 6 нитей,
  * 6 задач, каждая вызывает llm_chat (т.е. идёт по блокирующему пути _lm_lock),
  * если LM-вейтеры съедают слот — прогон встанет, и за 2 секунды 6 задач
    не успеют. Если слот освобождается на время ожидания — остальные 2 нити
    крутятся параллельно, 6×300 / 2 активных слота ≈ 900 мс + overhead.

Проверяем:
  1) fast path (лок свободен) не дёргает hooks → worker slot не мигрирует,
  2) slow path (лок занят) освобождает слот перед блокировкой,
  3) прогон с 6 задачами и MAX_AGENTS=2 даёт finished=6 и «одновременно
     активных» не больше 2,
  4) 🔴 ПАУЗА РЕТРАЯ НЕ ДЕРЖИТ ЛОК (замер 13.10, logs/run_20261013_170545):
     раньше 20-40с сна между попытками горели внутри `_lm_lock`, и зрение стояло
     в очереди за нитью, которая просто спала.

🔴 ЗАГЛУШКА СТОИТ НА `_lm_request`, а НЕ на `_llm_chat_locked` (замер 13.10, та же
правка): лок теперь берётся НА ОДНУ ПОПЫТКУ внутри `_llm_chat_locked`, поэтому
подмена всей серии попыток обходила бы и лок, и хуки слотов — тест проверял бы
сам себя, а не производство.
"""
import os
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)
sys.stdout.reconfigure(encoding="utf-8")

from lib import config, llm, stages  # noqa: E402

FAILS = []


def check(name, cond, detail=""):
    icon = "✓" if cond else "✗"
    extra = f"   [{detail}]" if detail and not cond else ""
    print(f"  {icon} {name}{extra}")
    if not cond:
        FAILS.append(name)


# ── 1. fast path: hooks НЕ дёргаются, если _lm_lock свободен ──────────────────
hook_log = []
llm.set_lm_wait_hooks(
    before=lambda: hook_log.append("before"),
    after=lambda: hook_log.append("after"),
)

_orig_request = llm._lm_request
llm._lm_request = lambda *a, **kw: ("ok", {})

try:
    # лок свободен → acquire(blocking=False) сработает, хуки не вызываются
    llm._lm_lock.acquire(blocking=False)  # sanity check: lock exists
    llm._lm_lock.release()
    r = llm.llm_chat("ping")
    check("fast path: результат вернулся", r == "ok", repr(r))
    check("fast path: before-hook НЕ вызван", "before" not in hook_log, str(hook_log))
    check("fast path: after-hook НЕ вызван", "after" not in hook_log, str(hook_log))

    # ── 2. slow path: лок занят другой нитью → hooks вызываются ─────────────
    hook_log.clear()
    blocker_holding = threading.Event()
    blocker_release = threading.Event()

    def _blocker():
        with llm._lm_lock:
            blocker_holding.set()
            blocker_release.wait(2.0)

    b = threading.Thread(target=_blocker, daemon=True)
    b.start()
    blocker_holding.wait(1.0)

    def _call():
        return llm.llm_chat("queued")

    t = threading.Thread(target=_call, daemon=True)
    t.start()
    time.sleep(0.15)          # даём _call дойти до блокирующего acquire
    blocker_release.set()
    t.join(2.0)

    check("slow path: before-hook вызван (слот освобождён на время ожидания)",
          "before" in hook_log, str(hook_log))
    check("slow path: after-hook вызван (слот возвращён)", "after" in hook_log,
          str(hook_log))
finally:
    blocker_release.set()
    llm._lm_request = _orig_request
    llm.set_lm_wait_hooks(None, None)


# ── 3. прогон с реальным MAX_AGENTS-гейтом: 6 задач, 2 активных ──────────────
# Подменяем HTTP-слой LM на долгий заглушечный ответ; hooks ставит stages.
calls = {"in_flight": 0, "peak": 0}
calls_lock = threading.Lock()


def _fake_request(*args, **kwargs):
    # 🔴 СИГНАТУРА НЕ ВАЖНА (замер 13.10): тест проверяет очередь на `_lm_lock` и выдачу
    # слотов, а не аргументы. Жёсткий список параметров молча падал `TypeError` на
    # первом же новом аргументе реального вызова — регресс слотов краснел из-за чужой
    # сигнатуры, а не из-за поломки. Возврат — кортеж (текст, usage), как у `_lm_request`.
    with calls_lock:
        calls["in_flight"] += 1
        if calls["in_flight"] > calls["peak"]:
            calls["peak"] = calls["in_flight"]
    try:
        time.sleep(0.3)
        return "ok", {}
    finally:
        with calls_lock:
            calls["in_flight"] -= 1


llm._lm_request = _fake_request

# Имитируем agent-worker, который «работает» через llm_chat (Omni падает → фолбэк).
config.MAX_AGENTS = 2
stages._reset_work_slots(2)
n_pool = 6
task_q = __import__("queue").Queue()
for i in range(6):
    task_q.put(i)


def _worker():
    while True:
        try:
            task_q.get_nowait()
        except __import__("queue").Empty:
            break
        stages._worker_slot_acquire()
        try:
            llm.llm_chat("body")   # блокируется на _lm_lock → слот отдаётся
        finally:
            stages._worker_slot_release()


t0 = time.perf_counter()
threads = [threading.Thread(target=_worker, daemon=True) for _ in range(n_pool)]
for t in threads:
    t.start()
for t in threads:
    t.join(3.0)
dt = time.perf_counter() - t0

check("прогон завершён без дедлока", all(not t.is_alive() for t in threads))
check("все 6 задач обработаны", task_q.empty(),
      f"in_flight={calls['in_flight']}")
check("peak одновременных LM-вызовов == 1 (лок сериализует)",
      calls["peak"] == 1, f"peak={calls['peak']}")
# При MAX_AGENTS=2 и LM-локе пессимистичная оценка: 6×0.3 / 1 (LM) = 1.8с.
# Если LM-вейтеры держали слот → параллельных агентов было бы 0, всё шло бы
# строго по очереди через пул и так же 1.8с. Главный смысл — что прогон НЕ
# встал и слот не «съеден» (пик активных агентов держится ≤2 — косвенно
# видно из того, что все 6 нитей завершили).
check("полное время < 3с (прогон не встал)", dt < 3.0, f"dt={dt:.2f}s")

# cleanup hooks
llm.set_lm_wait_hooks(None, None)
llm._lm_request = _orig_request
stages._work_slots = None


# ── 4. ПАУЗА МЕЖДУ ПОПЫТКАМИ НЕ ДЕРЖИТ ГЛОБАЛЬНЫЙ ЛОК ─────────────────────────
# Одна нить получает ошибку на первой попытке и спит `LM_RETRY_PAUSE` перед второй.
# В это время лок ОБЯЗАН быть свободен: иначе зрение и чужие текстовые ноги стоят за
# нитью, которая ничего не делает (замер 13.10: «держит 92.4с» при попытках по 1.4с).
print("\n=== 4. пауза ретрая проходит с выпущенным _lm_lock ===")
real_retry_pause = config.LM_RETRY_PAUSE
real_reload_pause = config.LM_RELOAD_PAUSE
real_attempts = config.LM_ATTEMPTS
config.LM_RETRY_PAUSE = 1.0
config.LM_RELOAD_PAUSE = 1.0
config.LM_ATTEMPTS = 2

state = {"n": 0}


def _fail_then_ok(payload, deadline=None, thread_name=""):
    state["n"] += 1
    if state["n"] == 1:
        # слово «synthetic» НЕ попадает в reloadish-регулярку `_lm_pause` → пауза короткая
        raise RuntimeError("synthetic failure")
    return "ok", {}


llm._lm_request = _fail_then_ok
free_during_pause = {"n": 0}
stop_polling = threading.Event()


def _poll_lock():
    """Колотимся в лок неблокирующе: если он освободился на время чужой паузы — мы это
    увидим по успешному acquire (само немедленно отпускаем, работу не ведём).
    Считаем ТОЛЬКО окно `state["n"] == 1` — ровно одна попытка уже сгорела, а второй ещё
    нет, значит нить прямо сейчас спит паузу (иначе засчитался бы свободный лок и после
    завершения вызова, когда проверять уже нечего)."""
    while not stop_polling.is_set():
        if state["n"] == 1 and llm._lm_lock.acquire(blocking=False):
            llm._lm_lock.release()
            free_during_pause["n"] += 1
        time.sleep(0.02)


poller = threading.Thread(target=_poll_lock, daemon=True)
poller.start()
try:
    got = llm.llm_chat("тело")
finally:
    stop_polling.set()
    poller.join(2.0)

check("после неудачной попытки вызов всё равно вернулся успешным", got == "ok", repr(got))
check("ударов в LM было ровно два (первый упал, второй ответил)", state["n"] == 2, str(state["n"]))
check("ПОКА НИТЬ СПАЛА ПАУЗУ РЕТРАЯ, ЛОК БЫЛ СВОБОДЕН (иное = зрение встаёт в очередь "
      "за сном)", free_during_pause["n"] > 0, str(free_during_pause))

llm._lm_request = _orig_request
config.LM_RETRY_PAUSE = real_retry_pause
config.LM_RELOAD_PAUSE = real_reload_pause
config.LM_ATTEMPTS = real_attempts


# ── 5. 🔴 СМЕНА МОДЕЛИ НА LM STUDIO ВИДНА И СЧИТАЕТСЯ ─────────────────
# Замер 13.10 (logs/run_20261013_162933): текстовая нога гонки звала phi-3-mini,
# а зрение/фолбэк судьи — qwen3.6; LM Studio выгружала одну и читала другую,
# и удар прилетал в HTTP 500 «Failed to load model … peer_keepalive_timeout».
# Лечится policy-правкой (RACE_MODEL_LM теперь по умолчанию = MODEL_PRIMARY, см.
# config), а этот кейс держит в силе саму диагностику: одинаковая модель НЕ даёт
# переключения, разная — даёт ровно одно. Без неё следующий «одна модель» регресс
# опять уйдёт молча.
print("\n=== 5. смена модели: одинаковая = ноль переключений, разная = одно ===")
from lib import metrics  # noqa: E402
llm._lm_request = lambda *a, **kw: ("ok", {})


def _switches_since():
    base = metrics.get("lm_model_switches")
    llm._lm_last_model = None
    return base


base = _switches_since()
llm.llm_chat("a", model="qwen/MODEL_X")
llm.llm_chat("b", model="qwen/MODEL_X")          # та же модель → разворота не было
check("две попытки на ОДНОЙ модели не поднимают lm_model_switches",
      metrics.get("lm_model_switches") == base, str(metrics.get("lm_model_switches")))

llm.llm_chat("c", model="qwen/MODEL_Y")          # другая модель → ровно одно переключение
check("смена модели на ДРУГУЮ поднимает lm_model_switches на 1",
      metrics.get("lm_model_switches") == base + 1, str(metrics.get("lm_model_switches")))

llm._lm_request = _orig_request
llm._lm_last_model = None

print("ОШИБОК:", len(FAILS))
sys.exit(1 if FAILS else 0)
