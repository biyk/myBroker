"""Метрики пайплайна (прототип). Счётчики + засечки времени + контекст прогона.
Сохраняется в temp/metrics.json: последняя сводка + история прогонов
(до config.METRICS_HISTORY).
Контекст (`set_context`) — чем именно гоняли: модели, бэкенд, Laya вкл/выкл, хеши
промптов. Без него история прогонов бесполезна: «до/после правки» неразличимы.
Отладка/углубление метрик — позже, по просьбе пользователя.
Потоки: счётчики под локом, стек засечек — локальный для каждого потока,
иначе в 2-потоковом прогоне замеры перепутались бы между сообщениями."""
import json
import os
import threading
import time
from contextlib import contextmanager
from datetime import datetime

from . import config

_lock = threading.Lock()
_counters = {}
_timings = {}
_context = {}
_local = threading.local()
_started = time.time()


def set_context(**kw):
    """Запомнить, ЧЕМ гоняли (модели/бэкенд/промпты). Вызывается один раз из pipeline.
    Попадает и в текущий снимок, и в историю — прогоны становятся сравнимыми."""
    with _lock:
        _context.update(kw)
    return dict(_context)


def get_context():
    with _lock:
        return dict(_context)


def inc(name, n=1):
    with _lock:
        _counters[name] = _counters.get(name, 0) + n


def get(name, default=0):
    return _counters.get(name, default)


@contextmanager
def span(name):
    """Засечка времени: with span('stage1'): ... Вложенные span суммируются отдельно."""
    stack = getattr(_local, "stack", None)
    if stack is None:
        stack = _local.stack = []
    stack.append([name, time.perf_counter()])
    try:
        yield
    finally:
        label, t0 = stack.pop()
        dt = time.perf_counter() - t0
        with _lock:
            _timings[label] = _timings.get(label, 0.0) + dt


def snapshot():
    return {
        "run_started": datetime.fromtimestamp(_started).isoformat(timespec="seconds"),
        "duration_sec": round(time.time() - _started, 1),
        "context": dict(_context),
        "counters": dict(_counters),
        "timings_sec": {k: round(v, 1) for k, v in _timings.items()},
    }


def save():
    snap = snapshot()
    history = []
    if os.path.exists(config.METRICS_FILE):
        try:
            with open(config.METRICS_FILE, encoding="utf-8") as f:
                history = json.load(f).get("runs", [])
        except Exception:
            history = []
    history.append(snap)
    os.makedirs(config.TEMP_DIR, exist_ok=True)
    keep = max(1, int(getattr(config, "METRICS_HISTORY", 20)))
    with open(config.METRICS_FILE, "w", encoding="utf-8") as f:
        json.dump({"last": snap, "runs": history[-keep:]}, f, ensure_ascii=False, indent=2)
    return snap


def judge_risk(counters=None):
    """§3.1: отношение правок судьи к живым вызовам. Возвращает (corr, calls, rate)
    или None, если судья ни разу не вызывался (делить на ноль незачем)."""
    c = counters if counters is not None else _counters
    calls = c.get("judge_calls", 0)
    corr = c.get("judge_corrections_applied", 0)
    if not calls:
        return None
    return corr, calls, corr / calls


def print_summary():
    snap = save()
    print("\n--- Метрики (прототип) ---")
    ctx = snap.get("context") or {}
    if ctx:
        # чем гоняли — без этой строки два прогона в истории не различить
        print("  контекст: " + ", ".join(f"{k}={v}" for k, v in sorted(ctx.items()) if v not in (None, "")))
    for k, v in sorted(snap["counters"].items()):
        print(f"  {k}: {v}")
    # §3.1: индикатор риска судьи — не сырой счётчик, а вывод по нему.
    jr = judge_risk(snap["counters"])
    if jr:
        corr, calls, rate = jr
        alert = config.JUDGE_CORRECTION_ALERT
        verdict = "ПОРА МЕНЯТЬ МОДЕЛЬ" if rate >= alert else "в норме"
        print(f"  индикатор судьи: правки/вызовы = {corr}/{calls} = {rate:.0%} "
              f"(порог {alert:.0%}) — {verdict}")
    for k, v in sorted(snap["timings_sec"].items()):
        print(f"  время {k}: {v}с")
    print(f"  всего: {snap['duration_sec']}с  (история: {config.METRICS_FILE})")
