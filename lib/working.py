"""Хранилище рабочих данных пайплайна: working.json с файловым локом.
Лок — working.json.lock (PID), примитив общий с TARGETS — `lib/fslock.py`.
Запись атомарная: temp-файл + os.replace."""
import json
import os
from datetime import datetime

from . import config, fslock, metrics


class Locked(fslock.FileLock):
    """Контекст-менеджер: лочит working.json на время правки (поток + файл).

    Раньше лок был написан здесь руками и в двух местах тек мимо: при любой неудаче
    чтения PID (`int('')`, пустой/битый файл) замок удалялся безусловно — второй процесс
    тем самым снимал лок с ЖИВОГО владельца; а потоковый RLock был глобальный по модулю,
    так что вложенный вход ждал себя до `LOCK_TIMEOUT`. Теперь это обёртка над общим
    `fslock.FileLock`: путь замка (`working.json.lock` в корне) и сигнатура не изменились,
    `TimeoutError` по-прежнему бросается (через подкласс `LockTimeout`).
    """

    def __init__(self, timeout=config.LOCK_TIMEOUT):
        super().__init__("working.json", timeout=timeout, path=config.LOCK_FILE)


def _now():
    return datetime.now().isoformat(timespec="seconds")


def _empty():
    return {"meta": {"created": _now(), "updated": _now()}, "signals": [], "bonds": [], "processed_msg_ids": []}


def load():
    if not os.path.exists(config.WORKING_FILE):
        return _empty()
    with open(config.WORKING_FILE, encoding="utf-8") as f:
        data = json.load(f)
    # файл правят руками, и он уже пережил не один сбой: отсутствующий ключ не должен
    # ронять каждую запись на KeyError ('meta' ловил именно так)
    data.setdefault("meta", {"created": _now(), "updated": _now()})
    for key in ("signals", "bonds", "processed_msg_ids"):
        data.setdefault(key, [])
    return data


def _save_unlocked(data):
    data["meta"]["updated"] = _now()
    tmp = config.WORKING_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, config.WORKING_FILE)


def is_processed(msg_id):
    return msg_id in load().get("processed_msg_ids", [])


def _next_sid(data, msg_id):
    """Уникальный id сигнала внутри сообщения (по нему потом обновляем status)."""
    used = 0
    for s in data["signals"]:
        sid = str(s.get("sid") or "")
        if sid.startswith(f"{msg_id}-"):
            try:
                used = max(used, int(sid.split("-", 1)[1]))
            except ValueError:
                pass
    return f"{msg_id}-{used + 1}"


def commit(msg_id, date, extraction, source, verified=True):
    """Лочит файл, дедуплицирует по (msg_id+ticker+name / msg_id+isin), дописывает
    signals/bonds и помечает msg_id обработанным (пустые сообщения — тоже)."""
    with Locked():
        data = load()
        existing_sig = {(s["msg_id"], s.get("ticker"), s.get("name")) for s in data["signals"]}
        for sig in extraction.get("signals", []):
            key = (msg_id, sig.get("ticker"), sig.get("name"))
            if key in existing_sig:
                metrics.inc("signals_deduped")
                continue
            sig = dict(sig)
            sig.update({"sid": _next_sid(data, msg_id), "msg_id": msg_id, "date": date,
                        "source": source, "verified": verified, "status": "pending"})
            data["signals"].append(sig)
            metrics.inc("signals_committed")
        existing_bond = {(b["msg_id"], b.get("isin") or b.get("name")) for b in data["bonds"]}
        for bond in extraction.get("bonds", []):
            key = (msg_id, bond.get("isin") or bond.get("name"))
            if key in existing_bond:
                metrics.inc("bonds_deduped")
                continue
            bond = dict(bond)
            bond.update({"msg_id": msg_id, "date": date, "source": source, "verified": verified})
            data["bonds"].append(bond)
            metrics.inc("bonds_committed")
        # сообщение считается обработанным ВСЕГДА, а не только когда из него что-то
        # вытащили: иначе пустые сообщения (скрин без тикеров, оффтоп) заново
        # прогоняются через зрение и агента при каждом запуске.
        if msg_id not in data.get("processed_msg_ids", []):
            data.setdefault("processed_msg_ids", []).append(msg_id)
        _save_unlocked(data)
    return len(extraction.get("signals", [])), len(extraction.get("bonds", []))


def mark_signal_processed(sid, status="done", msg_id=None, ticker=None):
    """Обновляет status сигнала по уникальному sid (фолбэк — по msg_id+ticker)."""
    with Locked():
        data = load()
        for s in data["signals"]:
            if sid and s.get("sid") == sid:
                s["status"] = status
            elif not sid and msg_id is not None and s.get("msg_id") == msg_id \
                    and s.get("ticker") == ticker:
                s["status"] = status
        _save_unlocked(data)
