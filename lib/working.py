"""Хранилище рабочих данных пайплайна: working.json с файловым локом.
Лок — working.json.lock (PID), примитив общий с TARGETS — `lib/fslock.py`.
Запись атомарная: temp-файл + os.replace."""
import json
import os
from datetime import datetime

from . import config, fslock, metrics


# 🔴 Идентификатор текущего запуска пайплайна: merge-политика `commit` различает
# «две ноги одного прогона» (text/attach) — консервативное И по `verified`, и
# «ноги разных прогонов» — last-writer-wins: свежий судья перетирает старый флаг.
# Без этого `judge_failed` при мёртвом роутере становился пожизненным приговором
# (случай FEES 14.10: msg 2916 при живом Omni вернул verified=true, но залипший
# false не отпускал запись, TARGETS не обновился).
_RUN_ID = None


def run_id():
    global _RUN_ID
    if _RUN_ID is None:
        _RUN_ID = datetime.now().strftime("%Y%m%d_%H%M%S") + "_pid" + str(os.getpid())
    return _RUN_ID


def set_run_id(rid):
    """Явная установка из pipeline.py — обычно stem журнала, чтобы совпадало с логом."""
    global _RUN_ID
    _RUN_ID = rid if rid else None


def reset_run_id():
    """Только для тестов: вернуть к авто-генерации."""
    global _RUN_ID
    _RUN_ID = None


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
    return {"meta": {"created": _now(), "updated": _now()}, "signals": [], "bonds": [],
            "processed_msg_ids": [], "deferred_msg_ids": []}


def load():
    if not os.path.exists(config.WORKING_FILE):
        return _empty()
    with open(config.WORKING_FILE, encoding="utf-8") as f:
        data = json.load(f)
    # файл правят руками, и он уже пережил не один сбой: отсутствующий ключ не должен
    # ронять каждую запись на KeyError ('meta' ловил именно так)
    data.setdefault("meta", {"created": _now(), "updated": _now()})
    for key in ("signals", "bonds", "processed_msg_ids", "deferred_msg_ids"):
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


def is_deferred(msg_id):
    """Отложено ли сообщение (Laya/prompt помечают его как «несколько бумаг»)."""
    return any(d.get("id") == msg_id for d in load().get("deferred_msg_ids", []))


def add_deferred(msg_id, reason, date="", text=""):
    """Отложить сообщение/атом: НЕ обрабатывать сейчас, записать id с причиной для
    последующего прохода другой модель/алгоритмом. Идемпотентно по id. `text` — сырой
    текст куска (для атомов с составным id msg_id:абзац:строка), чтобы будущий проход
    видел, что именно паркуем, не перечитывая исходный экспорт."""
    with Locked():
        data = load()
        deferred = data.setdefault("deferred_msg_ids", [])
        if any(d.get("id") == msg_id for d in deferred):
            return False
        rec = {"id": msg_id, "reason": reason, "date": date}
        if text:
            rec["text"] = text
        deferred.append(rec)
        data["meta"].setdefault("deferred_count", 0)
        data["meta"]["deferred_count"] = len(deferred)
        _save_unlocked(data)
    metrics.inc("messages_deferred")
    return True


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


def _merge_level(existing, incoming, fields):
    """Слияние вариант B: дополняем ПУСТЫЕ поля значениями из нового прохода,
    не затирая уже заданное. Возвращает True, если реально что-то дописали."""
    changed = False
    for f in fields:
        cur = existing.get(f)
        new = incoming.get(f)
        if (cur is None or cur == "") and new not in (None, ""):
            existing[f] = new
            changed = True
    return changed


def commit(msg_id, date, extraction, source, verified=True):
    """Лочит файл, дедуплицирует по (msg_id+ticker+name / msg_id+isin) и дописывает
    signals/bonds, помечая msg_id обработанным (пустые сообщения — тоже).
    🔴 Вариант B: повторный проход по тому же ключу НЕ отбрасывается, а сливается
    поле-по-полю (текст дал таргет, фото дало стоп -> обе цифры в одной записи).
    `verified` внутри одного прогона (text/attach — две ноги) — консервативное И;
    между разными прогонами (разный `run_id`) — last-writer-wins: свежий судья
    перетирает старый флаг. Если слияние принесло новый уровень, незакрытый сигнал
    возвращается в pending, чтобы финал его применил."""
    with Locked():
        data = load()
        rid = run_id()
        sig_index = {(s["msg_id"], s.get("ticker"), s.get("name")): s for s in data["signals"]}
        for sig in extraction.get("signals", []):
            key = (msg_id, sig.get("ticker"), sig.get("name"))
            existing = sig_index.get(key)
            if existing is not None:
                # судья финальный: две ноги одного прогона понижают флаг, если ХОТЬ
                # одна усомнилась; между прогонами последний судья решает — только он
                # знает правду после починки OmniRouter.
                same_run = existing.get("run_id") == rid
                if same_run:
                    new_verified = bool(existing.get("verified")) and bool(verified)
                else:
                    new_verified = bool(verified)
                changed = _merge_level(existing, sig, ("target", "target_pct", "stop",
                                                       "dividend", "horizon", "direction", "quote"))
                if new_verified != bool(existing.get("verified")):
                    existing["verified"] = new_verified
                    changed = True
                if not same_run:
                    existing["run_id"] = rid
                    changed = True
                if changed and existing.get("status") not in (None, "pending", "lock_timeout"):
                    # пришли новые уровни после того, как сигнал уже применён -> повтор
                    existing["status"] = "pending"
                metrics.inc("signals_merged")
                continue
            sig = dict(sig)
            sig.update({"sid": _next_sid(data, msg_id), "msg_id": msg_id, "date": date,
                        "source": source, "verified": verified, "status": "pending",
                        "run_id": rid})
            data["signals"].append(sig)
            sig_index[key] = sig
            metrics.inc("signals_committed")
        bond_index = {(b["msg_id"], b.get("isin") or b.get("name")): b for b in data["bonds"]}
        for bond in extraction.get("bonds", []):
            key = (msg_id, bond.get("isin") or bond.get("name"))
            existing = bond_index.get(key)
            if existing is not None:
                same_run = existing.get("run_id") == rid
                if same_run:
                    new_verified = bool(existing.get("verified")) and bool(verified)
                else:
                    new_verified = bool(verified)
                changed = _merge_level(existing, bond, ("isin", "coupon_note"))
                if not existing.get("isin") and bond.get("isin"):
                    existing["isin"] = bond["isin"]
                    changed = True
                if new_verified != bool(existing.get("verified")):
                    existing["verified"] = new_verified
                    changed = True
                if not same_run:
                    existing["run_id"] = rid
                    changed = True
                metrics.inc("bonds_merged")
                continue
            bond = dict(bond)
            bond.update({"msg_id": msg_id, "date": date, "source": source,
                         "verified": verified, "run_id": rid})
            data["bonds"].append(bond)
            bond_index[key] = bond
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


def _base_msg_id(did):
    """Из составного id deferred ('2916:1:None') или числа (2916) → int или None."""
    try:
        return int(str(did).split(":")[0])
    except (ValueError, AttributeError, TypeError):
        return None


def prune_to(msg_ids):
    """🔴 Срез по входу прогона: убирает из working.json всё, чей msg_id НЕ входит
    в msg_ids текущего входа. Старые записи переносятся в working.archive.json
    (накапливается между запусками, дедуп по ключам). Возвращает dict счётчиков.

    Идея заказчика: «после того как мы отработали мы очищаем его от старых данных».
    Работает ДО производства — старые сигналы не мешают финалу, а текущие msg_ids
    всегда в working.json после коммита."""
    current = set(msg_ids)
    archive_path = os.path.join(os.path.dirname(config.WORKING_FILE), "working.archive.json")

    def is_cur(entry):
        mid = entry.get("msg_id")
        return mid is not None and mid in current

    with Locked():
        data = load()

        keep_s = [s for s in data["signals"] if is_cur(s)]
        drop_s = [s for s in data["signals"] if not is_cur(s)]
        keep_b = [b for b in data["bonds"] if is_cur(b)]
        drop_b = [b for b in data["bonds"] if not is_cur(b)]
        keep_p = [i for i in data["processed_msg_ids"] if i in current]
        drop_p = [i for i in data["processed_msg_ids"] if i not in current]
        keep_d = [d for d in data["deferred_msg_ids"] if _base_msg_id(d.get("id")) in current]
        drop_d = [d for d in data["deferred_msg_ids"] if _base_msg_id(d.get("id")) not in current]

        data["signals"] = keep_s
        data["bonds"] = keep_b
        data["processed_msg_ids"] = keep_p
        data["deferred_msg_ids"] = keep_d
        _save_unlocked(data)

    # архив — вне лока (он не участвует в гонке потоков пайплайна)
    arch = {"signals": [], "bonds": [], "processed_msg_ids": [], "deferred_msg_ids": [], "meta": {}}
    if os.path.exists(archive_path):
        try:
            with open(archive_path, encoding="utf-8") as f:
                loaded = json.load(f)
            for k in arch:
                if k in loaded:
                    arch[k] = loaded[k]
        except Exception:
            pass  # поврежденный архив не роняет срез, пересоздадим

    sig_keys = {(s.get("msg_id"), s.get("ticker"), s.get("name")) for s in arch["signals"]}
    for s in drop_s:
        k = (s.get("msg_id"), s.get("ticker"), s.get("name"))
        if k not in sig_keys:
            arch["signals"].append(s)
            sig_keys.add(k)

    bond_keys = {(b.get("msg_id"), b.get("isin") or b.get("name")) for b in arch["bonds"]}
    for b in drop_b:
        k = (b.get("msg_id"), b.get("isin") or b.get("name"))
        if k not in bond_keys:
            arch["bonds"].append(b)
            bond_keys.add(k)

    arch["processed_msg_ids"] = sorted(set(arch["processed_msg_ids"]) | set(drop_p))
    arch_def_ids = {str(d.get("id")) for d in arch["deferred_msg_ids"]}
    for d in drop_d:
        if str(d.get("id")) not in arch_def_ids:
            arch["deferred_msg_ids"].append(d)
            arch_def_ids.add(str(d.get("id")))

    arch["meta"]["updated"] = _now()
    tmp = archive_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(arch, f, ensure_ascii=False, indent=2)
    os.replace(tmp, archive_path)

    metrics.inc("working_pruned_signals", len(drop_s))
    metrics.inc("working_pruned_bonds", len(drop_b))
    return {"sig_kept": len(keep_s), "sig_arch": len(drop_s),
            "bond_kept": len(keep_b), "bond_arch": len(drop_b),
            "archive_path": archive_path}
