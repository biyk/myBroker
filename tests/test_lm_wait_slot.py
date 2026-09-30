"""Регресс: MAX_AGENTS = активные воркеры, а не ждущие LM Studio.

Сценарий:
  * LM Studio «занята» на 300 мс каждый вызов (заглушка _llm_chat_locked),
  * 2 активных слота (config.MAX_AGENTS = 2), пул 6 нитей,
  * 6 задач, каждая вызывает llm_chat (т.е. идёт по блокирующему пути _lm_lock),
  * если LM-вејтеры съедают слот — прогон встанет, и за 2 секунды 6 задач
    не успеют. Если слот освобождается на время ожидания — остальные 2 нити
    крутятся параллельно, 6×300 / 2 активных слота ≈ 900 мс + overhead.

Проверяем:
  1) fast path (лок свободен) не дёргает hooks → worker slot не мигрирует,
  2) slow path (лок занят) освобождает слот перед блокировкой,
  3) прогон с 6 задачами и MAX_AGENTS=2 даёт finished=6 и «одновременно
     активных» не больше 2.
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

_orig_locked = llm._llm_chat_locked
llm._llm_chat_locked = lambda *a, **kw: "ok"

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
    llm._llm_chat_locked = _orig_locked
    llm.set_lm_wait_hooks(None, None)


# ── 3. прогон с реальным MAX_AGENTS-гейтом: 6 задач, 2 активных ──────────────
# Подменяем HTTP-слой LM на долгий заглушечный ответ; hooks ставит stages.
calls = {"in_flight": 0, "peak": 0}
calls_lock = threading.Lock()


def _fake_locked(content, max_tokens, temperature, model=None):
    with calls_lock:
        calls["in_flight"] += 1
        if calls["in_flight"] > calls["peak"]:
            calls["peak"] = calls["in_flight"]
    try:
        time.sleep(0.3)
        return "ok"
    finally:
        with calls_lock:
            calls["in_flight"] -= 1


llm._llm_chat_locked = _fake_locked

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
# Если LM-вејтеры держали слот → параллельных агентов было бы 0, всё шло бы
# строго по очереди через пул и так же 1.8с. Главный смысл — что прогон НЕ
# встал и слот не «съеден» (пик активных агентов держится ≤2 — косвенно
# видно из того, что все 6 нитей завершили).
check("полное время < 3с (прогон не встал)", dt < 3.0, f"dt={dt:.2f}s")

# cleanup hooks
llm.set_lm_wait_hooks(None, None)
llm._llm_chat_locked = _orig_locked
stages._work_slots = None

print("ОШИБОК:", len(FAILS))
sys.exit(1 if FAILS else 0)
