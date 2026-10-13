"""Ватчдог зависания: если прогон молчит — печатает, ГДЕ именно он стоит.

Зачем: 09.10 (logs/run_20261009_104755) производство встало на три часа. Признаки
были ровно нулевые: у процесса — ни одного ESTABLISHED-сокета, LM Studio отвечает за
77 мс, в журнале тишина, а нити агентов напечатали «получил задачу» и замолчали
(следующая строка кода — блокирующее ожидание рабочего слота без таймаута). Глазом
отличить «думает» от «встал» было нельзя.

Теперь: `start()` поднимает демон-нить, которая каждые WATCHDOG_SEC смотрит на
`runlog.idle_seconds()`. Как только тишина превышает STALL_DUMP_SEC — в консоль и в
JSONL ложится ПОЛНЫЙ дамп: стек каждой живой нити (без обрезки), размеры очередей,
свободные рабочие слоты, кто держит лок LM Studio и сколько уже держит, какие
сообщения в работе и с какого момента. Повтор — только если тишина удвоилась, чтобы
не забить лог.

`dump()` открыт и для вызова из кода: предупреждение о долгом ожидании слота само
просит у ватчдога срез состояния.

Замер: python tests/test_slot_leak.py (механика слотов), python temp/stall_probe.py
(ручной прогон ватчдога на намеренно зависшем прогоне).
"""
import sys
import threading
import traceback

from . import config, runlog

_guard = threading.Lock()
_thread = None
_stop_evt = None
_diag = None
_next_dump_at = 0.0        # порог тишины, при котором следующий дамп уже созрел
_dumps = 0


def _stack_of(frame, depth=None):
    """Стек кадра целиком — от корня до текущего кадра. Обрезки нет намеренно."""
    return "".join(traceback.format_stack(frame, limit=depth))


def thread_stacks():
    """[{name, daemon, ident, stack}] по всем живым нитям процесса."""
    frames = sys._current_frames()
    me = threading.get_ident()
    out = []
    for th in threading.enumerate():
        frame = frames.get(th.ident)
        out.append({
            "name": th.name,
            "daemon": th.daemon,
            "current": th.ident == me,
            "stack": _stack_of(frame) if frame is not None else "(кадра нет — нить уже умерла)",
        })
    return out


def dump(reason="stall", idle_sec=None, diag=None):
    """Один срез состояния: печать в консоль + событие `stall_dump` в JSONL.
    Никогда не бросает — диагностика не имеет права ронять боевой прогон."""
    global _dumps
    try:
        payload = dict(diag or {})
        stacks = thread_stacks()
        head = f"=== ВАТЧДОГ: {reason}"
        if idle_sec is not None:
            head += f", в журнале тишина {idle_sec:.0f}с"
        head += " ==="
        print(head, flush=True)
        if payload:
            print("      срез: " + ", ".join(f"{k}={v}" for k, v in sorted(payload.items())),
                  flush=True)
        for i, s in enumerate(stacks, 1):
            mark = "← я" if s["current"] else ""
            print(f"      нить {i}/{len(stacks)}: {s['name']}"
                  f"{' (daemon)' if s['daemon'] else ''} {mark}", flush=True)
            for line in s["stack"].rstrip().splitlines():
                print("        " + line.rstrip(), flush=True)
        runlog.event("stall_dump", reason=reason, idle_sec=round(idle_sec or 0.0, 1),
                     threads=stacks, diag=payload)
        with _guard:
            _dumps += 1
        return {"reason": reason, "idle_sec": idle_sec, "threads": len(stacks),
                "diag": payload}
    except Exception as e:                      # ватчдог немой — хуже зависания
        print(f"      [watchdog] дамп не удался: {type(e).__name__}: {e}", flush=True)
        return None


def _loop(quiet_sec, interval_sec):
    global _next_dump_at
    _next_dump_at = quiet_sec
    while not _stop_evt.wait(interval_sec):
        try:
            idle = runlog.idle_seconds()
        except Exception:
            continue
        if idle is None:
            continue
        if idle < _next_dump_at:
            continue
        dump(reason=f"тишина {idle:.0f}с", idle_sec=idle, diag=(_diag() if _diag else None))
        # следующий — только когда станет вдвое хуже: лог не забивается, но и
        # «стало заметно хуже» не теряется
        _next_dump_at = max(_next_dump_at * 2, quiet_sec)


def start(diag=None, quiet_sec=None, interval_sec=None):
    """Поднять ватчдог. Повторный вызов — no-op (в одном прогоне один наблюдатель).
    `diag` — безаргументная функция, возвращающая словарь среза состояния."""
    global _thread, _stop_evt, _diag
    with _guard:
        if _thread is not None and _thread.is_alive():
            return False
        quiet = config.STALL_DUMP_SEC if quiet_sec is None else quiet_sec
        step = config.WATCHDOG_SEC if interval_sec is None else interval_sec
        _diag = diag
        _stop_evt = threading.Event()
        _thread = threading.Thread(target=_loop, args=(quiet, step),
                                   name="watchdog", daemon=True)
        _thread.start()
        print(f"      [watchdog] поднялся: тишина {quiet}с -> дамп стеков "
              f"(проверка каждые {step}с)", flush=True)
        return True


def stop():
    global _thread, _stop_evt, _diag
    with _guard:
        if _stop_evt is not None:
            _stop_evt.set()
        th, _thread = _thread, None
        _stop_evt = None
        _diag = None
    if th is not None:
        th.join(timeout=5)
        print(f"      [watchdog] остановлен (дампов сделано: {_dumps})", flush=True)
