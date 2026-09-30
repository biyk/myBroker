# -*- coding: utf-8 -*-
"""Клиент Laya — мгновенного decision-слоя (typed noul/choice/score за один
forward-pass, без генерации текста).

Зачем отдельный процесс: Laya тянет torch+transformers, которые не должны попадать
в глобальный Python пайплайна. Worker (lib/laya_worker.py) гоняется интерпретатором
.venv-laya и живёт постоянно: один forward за раз через stdin/stdout JSON-линии,
без HTTP-сервера. Глобальный модуль ленивый: стартует worker при первом запросе.

API:
    available() -> bool                 worker поднялся и готов
    decide(state, questions) -> dict     {qid: {type, value, confidence, ...}}
    noul(state, instructions, true=, false=) -> (p_true, conf)
    choice(state, instructions, criteria) -> (label, conf, probabilities)
При недоступности Laya decide() бросает LayaUnavailable — вызывающий код падает на
эвристику/старый путь (метрикa laya_unavailable_fallback)."""
import json
import os
import subprocess
import threading
import time

from . import config, metrics

_lock = threading.Lock()
_proc = None          # subprocess.Popen worker'а
_seq = 0              # id запроса
_ready = False


class LayaUnavailable(RuntimeError):
    pass


def _python_ok():
    return os.path.exists(config.LAYA_PYTHON)


def _spawn():
    """Поднять worker и дождаться строки ready."""
    global _proc, _ready
    if not _python_ok():
        raise LayaUnavailable(f"нет {config.LAYA_PYTHON} (создай .venv-laya)")
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    _proc = subprocess.Popen(
        [config.LAYA_PYTHON, config.LAYA_WORKER],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, encoding="utf-8", env=env, cwd=config.ROOT,
    )
    t0 = time.time()
    line = _proc.stdout.readline()
    if not line:
        raise LayaUnavailable("worker умер до готовности (см. laya_worker stderr)")
    try:
        info = json.loads(line)
    except Exception:
        raise LayaUnavailable(f"worker выдал мусор первым: {line[:120]}")
    if info.get("fatal"):
        raise LayaUnavailable(info["fatal"])
    if not info.get("ready"):
        raise LayaUnavailable(f"worker не прислал ready: {line[:120]}")
    _ready = True
    metrics.inc("laya_worker_starts")
    return info


def available():
    """Поднят ли worker (ленивый старт при первом вызове)."""
    if not config.LAYA_ENABLED:
        return False
    global _proc, _ready
    with _lock:
        if _ready and _proc and _proc.poll() is None:
            return True
        try:
            _spawn()
            return True
        except Exception as e:
            metrics.inc("laya_unavailable_fallback")
            _ready = False
            _proc = None
            print(f"[laya] недоступна: {e} — фолбэк на старый путь", flush=True)
            return False


def shutdown():
    global _proc, _ready
    with _lock:
        if _proc and _proc.poll() is None:
            try:
                _proc.stdin.close()
                _proc.wait(timeout=5)
            except Exception:
                _proc.kill()
        _proc = None
        _ready = False


def _ask(req, timeout):
    """Один запрос worker'у, с таймаутом по чтению строки."""
    global _seq
    with _lock:
        if not (_ready and _proc and _proc.poll() is None):
            _spawn()
        _seq += 1
        req["id"] = _seq
        _proc.stdin.write(json.dumps(req, ensure_ascii=False) + "\n")
        _proc.stdin.flush()
        # readline блокирующий; общий timeout грубо через poll процесса
        deadline = time.time() + timeout
        line = _proc.stdout.readline()
        if time.time() > deadline and not line:
            raise LayaUnavailable("таймаут ответа worker")
        if not line:
            raise LayaUnavailable("worker закрыл поток (упал?)")
        resp = json.loads(line)
        if not resp.get("ok"):
            raise LayaUnavailable(resp.get("error", "unknown"))
        return resp


def decide(state, questions, model=None, max_len=8192):
    """Один forward: ответы на все questions сразу. questions — словарь Laya:
       {"has_bonds": {"type":"noul","instructions":...,"criteria":{...}},
        "count": {"type":"choice","instructions":...,"criteria":{...}}}
    Возвращает answers: {qid: {...}}. Бросает LayaUnavailable при проблеме."""
    req = {"state": state, "questions": questions,
           "model": model or config.LAYA_MODEL, "max_len": max_len}
    if config.LAYA_MIN_CONFIDENCE > 0:
        req["min_confidence"] = config.LAYA_MIN_CONFIDENCE
    resp = _ask(req, timeout=config.LAYA_TIMEOUT)
    metrics.inc("laya_calls")
    return resp.get("answers", {})


def noul(state, instructions, true_desc="присутствует в тексте",
         false_desc="отсутствует в тексте"):
    """Да/нет-вероятность. -> (p_true 0..1, answer_confidence|None)."""
    q = {"_q": {"type": "noul", "instructions": instructions,
                "criteria": {"false": false_desc, "true": true_desc}}}
    ans = decide(state, q).get("_q", {})
    return float(ans.get("noul") or 0.0), ans.get("answer_confidence")


def choice(state, instructions, criteria):
    """Выбор одной метки из criteria {label: desc}. -> (label, conf, probabilities)."""
    q = {"_q": {"type": "choice", "instructions": instructions, "criteria": criteria}}
    ans = decide(state, q).get("_q", {})
    return ans.get("choice"), ans.get("answer_confidence"), ans.get("probabilities")
