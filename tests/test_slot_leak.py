# -*- coding: utf-8 -*-
"""Регресс зависания прогона: нить, НЕ из пула агентов, не имеет права забирать
рабочий слот, пока ждёт очередь на LM Studio.

Замер 09.10 (logs/run_20261009_104755): MAX_AGENTS=2, четыре сообщения, три часа
тишины. Нить `attach` и ноги гонки (`agent.extract_one` поднимает
ThreadPoolExecutor с нитями `race*`) при ожидании `_lm_lock` дёргали
`llm._after_lm_wait()` -> `stages._acquire_slot_after_lm()` -> `_worker_slot_acquire()`,
а тот НЕ проверял, было ли нити вообще положено держать слот. Слот уходил
навсегда: `race`-нить умирала вместе со своей ThreadPoolExecutor, а семафор
счёт не возвращал. Через две такие очереди семафор = 0, и все нити пула встали
на `_worker_slot_acquire()` — без сети, без таймаута, без строчки в логе.

Признаки вживую, по которым это опознаётся: у процесса ноль ESTABLISHED-сокетов,
LM Studio отвечает за миллисекунды, в журнале тишина, а агенты напечатали
«получил задачу» и больше ничего (следующая строка кода — как раз взятие слота).

Тест офлайновый: ни одного сетевого вызова, LM/Omni не трогаются.
    python tests/test_slot_leak.py
"""
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lib import config, stages            # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(f"  [{'OK ' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    if not ok:
        FAILS.append(name)


def _run_in_thread(fn, name):
    t = threading.Thread(target=fn, name=name, daemon=True)
    t.start()
    return t


# ---------------------------------------------------------------- 1. примитив
def test_phantom_thread_must_not_take_slot():
    """Свежая нить (не из пула агентов) прошла очередь на LM: слоты не изменились."""
    n = 2
    stages._reset_work_slots(n)
    before = stages.slots_free()

    def phantom():
        # ровно то, что делает llm_chat в slow path: отдать слот, подождать лок, взять back
        stages._release_slot_for_lm()
        time.sleep(0.02)
        stages._acquire_slot_after_lm()

    _run_in_thread(phantom, "race0").join(5)
    check("нитевая очередь на LM не забирает слот у пула агентов",
          stages.slots_free() == before,
          f"было {before}, стало {stages.slots_free()}")

    # три таких очереди (как три сообщения с гонкой) — тем более ничего не уходит
    for i in range(3):
        _run_in_thread(phantom, f"attach{i}").join(5)
    check("несколько очередей LM подряд не съедают семафор",
          stages.slots_free() == before,
          f"было {before}, стало {stages.slots_free()}")


def test_agent_thread_still_lends_and_returns():
    """Нить пула агентов по-прежнему отдаёт слот на время LM и забирает его обратно —
    иначе MAX_AGENTS снова станет «сколько ждать очереди»."""
    stages._reset_work_slots(2)
    seen = {}

    def agent():
        # _mark_slot_eligible появляется вместе с фиксом; на старом коде её нет
        mark = getattr(stages, "_mark_slot_eligible", None)
        if mark:
            mark()                            # как делает _agent_worker на входе
        stages._worker_slot_acquire()
        seen["held"] = stages.slots_free()
        stages._release_slot_for_lm()          # ушла в очередь на LM — слот отдан
        seen["during_lm"] = stages.slots_free()
        stages._acquire_slot_after_lm()        # вернулась — слот свой же и забрала
        seen["after"] = stages.slots_free()
        stages._worker_slot_release()

    _run_in_thread(agent, "agent0").join(5)
    check("агент держит слот во время работы", seen.get("held") == 1, str(seen))
    check("агент отдаёт слот, пока ждёт LM", seen.get("during_lm") == 2, str(seen))
    check("агент забирает свой слот обратно", seen.get("after") == 1, str(seen))
    check("после задачи слот возвращается в пул", stages.slots_free() == 2,
          str(stages.slots_free()))


# ---------------------------------------------------------------- 2. весь прогон
def test_produce_phase_does_not_deadlock_on_slots(monkey=None):
    """Боевой mechanics-тест: MAX_AGENTS=2, 4 сообщения. ДВЕ нити, слот не
    держивающие (attach-трек и нога гонки `race*`), проходят очередь на LM ДО того,
    как агенты возьмутся за задачи. Старый код: обе нити забирают по слоту и уходят
    (семафор никто не возвращает) -> свободных слотов 0 -> `run_produce_phase` не
    возвращается никогда, агенты молчат в `_worker_slot_acquire()`."""
    n_tasks = {"done": 0}
    lock = threading.Lock()

    def fake_extract(msg, message_text, attachment_text):
        """Мимикрия реального прохода: нить агента (слот держит) отдаёт слот на
        время очереди к LM, НО нога гонки — отдельная нить, слот не держала, и по
        выходе из очереди зовёт `_acquire_slot_after_lm()`. Старый код: нога забирает
        чужой слот и умирает с ним."""
        stages._release_slot_for_lm()
        leg = _run_in_thread(lambda: (time.sleep(0.02),
                                      stages._acquire_slot_after_lm()), "race1leg")
        leg.join(5)
        time.sleep(0.02)
        stages._acquire_slot_after_lm()
        with lock:
            n_tasks["done"] += 1
        return {"signals": [], "bonds": []}

    msgs = [{"id": 900000 + i, "date": "2026-10-09", "text": f"тест {i}",
             "source": "test", "attachments": []} for i in range(4)]

    old = (config.MAX_AGENTS, stages._extract_judge_commit, stages.working.is_processed,
           stages.working.is_deferred, stages.working.commit)
    config.MAX_AGENTS = 2
    stages._extract_judge_commit = fake_extract
    stages.working.is_processed = lambda mid: False
    stages.working.is_deferred = lambda mid: False
    stages.working.commit = lambda *a, **kw: None
    try:
        th = _run_in_thread(lambda: stages.run_produce_phase(msgs, no_fetch=True,
                                                            force=True), "produce")
        th.join(30)
        check("утечка слотов не обнулила семафор", stages._work_slots._value == 2,
              f"свободно {stages._work_slots._value}/2 после прогона")
        check("производство не встало на мёртвых слотах", not th.is_alive(),
              "нить run_produce_phase жива = агенты вечно ждут слот (тот самый 09.10)"
              if th.is_alive() else "")
        check("все сообщения обработаны", n_tasks["done"] == len(msgs),
              f"готово {n_tasks['done']}/{len(msgs)}")
    finally:
        (config.MAX_AGENTS, stages._extract_judge_commit, stages.working.is_processed,
         stages.working.is_deferred, stages.working.commit) = old


def main():
    print("=== test_slot_leak: утечка рабочих слотов через очередь на LM ===")
    test_phantom_thread_must_not_take_slot()
    test_agent_thread_still_lends_and_returns()
    test_produce_phase_does_not_deadlock_on_slots()
    print()
    if FAILS:
        print(f"ПРОВАЛЕНО: {len(FAILS)} — {', '.join(FAILS)}")
        print("Диагноз: слот уходит нити, которая его никогда не держала "
              "(_acquire_slot_after_lm -> _worker_slot_acquire без проверки права). "
              "Лечится в stages._mark_slot_eligible + guard в _worker_slot_acquire.")
        return 1
    print("ВСЁ ЗЕЛЕНО")
    return 0


if __name__ == "__main__":
    sys.exit(main())
