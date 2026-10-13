"""Журналирование прогона пайплайна: текстовый tee + структурированный JSONL.

Зачем: ретроспектива «что работает, а что ещё нет». Консоль жить не умеет —
закрыли окно, и следы прогона пропали. Здесь всё оседает на диске в logs/
(gitignore, локально):

    logs/<stem>.log     весь stdout/stderr дословно (tee), включая трейсбеки нитей
    logs/<stem>.jsonl   структурированные события: решение decision-слоя, СЫРЫЕ
                        ответы обеих ног гонки, вердикты судьи и его правки,
                        defer/repair/падения, таргеты, ошибки MOEX
    logs/<stem>.run     состав запуска (argv + контекст моделей/промптов)
    logs/LATEST         stem последнего прогона (чтобы replay работал без аргументов)

Правила:
  • 🔴 НИЧЕГО НЕ ОБРЕЗАЕМ — сырые ответы моделей пишутся целиком (AGENTS.md);
  • потокобезопасно: агенты в MAX_AGENTS нитей, у судьи/гонки свои нити;
  • модуль инертен, если start() не вызывали или LOG_ENABLED=0 — библиотеки можно
    импортировать и гонять в тестах без побочных эффектов;
  • ротация: храним последние LOG_KEEP_RUNS прогонов.

Запуск: python pipeline.py            (сам поднимает лог)
Разбор: python -m lib.replay runs|decisions|show|blame
"""
import atexit
import json
import os
import sys
import threading
import time
import traceback
from datetime import datetime

from . import config

_lock = threading.RLock()
_out = None            # файл .log (вторая цель записи tee)
_jsonl = None          # файл .jsonl
_stem = None
_console = None        # оригинальный sys.stdout, который мы подменили
_console_err = None
_started_at = None
_active = False        # журнал поднят (finish() опускает), чтобы start() был перезапускаем
_used = set()          # стебли, уже занятые в этом процессе (защита от повторного имени)

# Момент последней «жизни» прогона: любой print через tee или любое событие. Ватчдог
# по нему отличает «молчит, потому что думает в LM» от «молчит, потому что встал»
# (замер 09.10: три часа тишины при живом LM Studio и нулях сокетах у процесса).
_last_activity = None


def note_activity():
    global _last_activity
    _last_activity = time.monotonic()


def idle_seconds():
    """Сколько секунд с последней строки в журнале/консоли. None — если журнал ещё
    не поднимался (тогда ватчдогу не на что опираться)."""
    if _last_activity is None:
        return None
    return time.monotonic() - _last_activity


class _Tee:
    """Пишет в консоль И в файл прогона, ПО ОДНОЙ ЦЕЛОЙ СТРОКЕ за захват лока.

    Почему одного лока на write() мало: `print(x, flush=True)` состоит из ДВУХ вызовов
    write() — самого текста и перевода строки. Нить А пишет текст без «\n», между её
    записями вклинивается нить Б с целой строкой, и в журнале склейка
    (замер 09.10, logs/run_20261009_145506.log:33):
        [attach_worker] attach получил задачу после ожидания 0.0с      [produce] → attach_thread.join() ...
    а перевод строки нити А падает отдельной пустой строкой — читать такую разбивку
    по этапам невозможно, а именно она и нужна при разборе зависаний.
    Лечим стрим-буфером: наружу отдаём только набранные до «\n» куски; незаконченный
    хвост допечатывает flush() (print(flush=True) зовёт его ПОСЛЕ перевода
    строки, print(end='') — сразу).

    🔴 Буфер обязан быть у каждой нити свой (threading.local), а не один на всех: общий хвост
    без перевода строки (нить А ещё не дописала) склеивается с целой строкой нити Б
    ровно в том же месте, что и лечим. Ловит тест 10 в tests/test_runlog.py."""

    def __init__(self, stream, fh):
        self._stream = stream
        self._fh = fh
        self._tloc = threading.local()

    def _emit(self, data):
        """Только под `_lock`: один вызов — один цельный фрагмент в обе цели."""
        try:
            self._stream.write(data)
        except Exception:
            pass
        if self._fh is not None and not self._fh.closed:
            try:
                self._fh.write(data)
            except Exception:
                pass

    def write(self, data):
        if not data:
            return 0
        note_activity()
        buf = getattr(self._tloc, "buf", "") + data
        cut = buf.rfind("\n") + 1        # всё, что кончилось переводом строки
        if cut:
            with _lock:
                self._emit(buf[:cut])
            self._tloc.buf = buf[cut:]   # хвост принадлежит только этой нити
        else:
            self._tloc.buf = buf
        return len(data)

    def flush(self):
        rest = getattr(self._tloc, "buf", "")
        with _lock:
            if rest:
                self._emit(rest)
                self._tloc.buf = ""
            for s in (self._stream, self._fh):
                try:
                    if s is not None and not getattr(s, "closed", False):
                        s.flush()
                except Exception:
                    pass

    # прочее проксируем: у объекта sys.stdout спрашивают isatty/fileno/encoding
    def __getattr__(self, name):
        return getattr(self._stream, name)


def _now_iso():
    return datetime.now().isoformat(timespec="milliseconds")


# Нитевой контекст прохода: msg_id и род задачи. Ставится один раз на входе в
# _extract_judge_commit и подмешивляется в КАЖДОЕ событие ниже по стеку (гонка,
# судья, bonds-ветка) — иначе события шли бы анонимно и сопоставить их с
# конкретным сообщением было бы нельзя. Подписи функций agent/stages при этом
# не меняются (их патчат тесты, ломать их нельзя).
_ctx = threading.local()


def set_ctx(**kw):
    cur = getattr(_ctx, "kv", None)
    if cur is None:
        cur = _ctx.kv = {}
    cur.update(kw)
    return dict(cur)


def get_ctx():
    return dict(getattr(_ctx, "kv", {}) or {})


def clear_ctx():
    _ctx.kv = {}


def enabled():
    return bool(config.LOG_ENABLED)


def stem():
    return _stem


def log_path():
    return os.path.join(config.LOG_DIR, f"{_stem}.log") if _stem else None


def jsonl_path():
    return os.path.join(config.LOG_DIR, f"{_stem}.jsonl") if _stem else None


def _unique_stem():
    """Имя прогона с точностью до секунды. Если за эту же секунду журнал поднимали
    уже (тесты, быстрые повторы) — добавляем суффикс _2, _3, чтобы не затереть файл.
    Учитываем и занятые в этом процессе имена: ротация могла удалить .jsonl старого
    прогона, а его .log ещё жив — переиспользовать stem нельзя."""
    base = datetime.now().strftime("run_%Y%m%d_%H%M%S")
    n = 0
    while True:
        n += 1
        # суффикс с фиксированной шириной: тогда лексикографическая сортировка
        # совпадает с хронологической ("_11" вместо "_2" ломала бы ротацию)
        s = base if n == 1 else f"{base}_{n:03d}"
        if s in _used:
            continue
        if any(os.path.exists(os.path.join(config.LOG_DIR, s + ext))
               for ext in (".log", ".jsonl", ".run")):
            continue
        _used.add(s)
        return s


def rotate(keep=None):
    """Удалить старые прогоны, оставив только `keep` самых свежих."""
    keep = config.LOG_KEEP_RUNS if keep is None else keep
    d = config.LOG_DIR
    if not os.path.isdir(d):
        return []
    stems = sorted({f[:-6] for f in os.listdir(d) if f.endswith(".jsonl")}, reverse=True)
    gone = []
    for s in stems[keep:]:
        if s == _stem:
            continue          # текущий прогон не удаляем ни при каких раскладах
        for ext in (".log", ".jsonl", ".run"):
            p = os.path.join(d, s + ext)
            if os.path.exists(p):
                try:
                    os.remove(p)
                    gone.append(os.path.basename(p))
                except OSError:
                    pass
    return gone


def start(context=None, keep=None):
    """Поднять лог прогона: tee stdout/stderr в файл + JSONL + маркер запуска.
    Возвращает stem (или None, если логирование выключено). Пока журнал активен,
    повторный вызов — no-op; после finish() можно поднять следующий."""
    global _out, _jsonl, _stem, _console, _console_err, _started_at, _active
    with _lock:
        if not enabled():
            return None
        if _active:
            return _stem
        os.makedirs(config.LOG_DIR, exist_ok=True)
        _stem = _unique_stem()
        _started_at = datetime.now()
        # если tee уже поднят (двойной старт в одном процессе) — не вложен один в другой
        _console, _console_err = sys.stdout, sys.stderr
        try:
            _out = open(log_path(), "w", encoding="utf-8", errors="replace")
            _jsonl = open(jsonl_path(), "w", encoding="utf-8", errors="replace")
        except OSError as e:
            print(f"[LOG] не поднялся журнал прогона: {e}", flush=True)
            _stem = _out = _jsonl = None
            return None
        _active = True
        sys.stdout = _Tee(_console, _out)
        sys.stderr = _Tee(_console_err, _out)
        with open(os.path.join(config.LOG_DIR, _stem + ".run"), "w", encoding="utf-8") as f:
            json.dump({"stem": _stem, "started": _now_iso(), "argv": sys.argv,
                       "cwd": os.getcwd(), "python": sys.version.split()[0],
                       "context": context or {}}, f, ensure_ascii=False, indent=2)
        with open(os.path.join(config.LOG_DIR, "LATEST"), "w", encoding="utf-8") as f:
            f.write(_stem)
        removed = rotate(keep)
        event("run_start", stem=_stem, context=context or {},
              removed_old=removed, log=log_path(), jsonl=jsonl_path())
        atexit.register(finish, "atexit")
    return _stem


def event(_kind, /, live=None, **fields):
    """Одна структурированная запись в JSONL. Никогда не бросает: журнал не должен
    уронить боевой прогон. `live` — продублировать человекочитаемо в консоль.
    Первое имя позиционно-неименуемое, чтобы поле события не столкнулось с параметром.
    Поле с тем же именем `kind` тип события не перетирает — уезжает в parse_kind."""
    if "kind" in fields:
        fields["parse_kind"] = fields.pop("kind")
    note_activity()
    if _jsonl is None or _jsonl.closed:
        if live and config.LOG_LIVE_PRINT:
            print(live, flush=True)
        return
    rec = {"ts": _now_iso(), "thread": threading.current_thread().name, "kind": _kind}
    ctx = get_ctx()
    rec.update(ctx)
    # None-поле не должно затирать контекст нити (msg_id вызывающий может не передавать)
    for k, v in fields.items():
        if v is None and k in ctx:
            continue
        rec[k] = v
    try:
        with _lock:
            _jsonl.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
            _jsonl.flush()
    except Exception:
        pass
    if live is None and config.LOG_LIVE_PRINT:
        live = _live_line(_kind, fields)
    if live and config.LOG_LIVE_PRINT:
        print(live, flush=True)


def _live_line(kind, fields):
    """Короткая человекочитаемая строка для консоли (в JSONL при этом идёт полная)."""
    mid = fields.get("msg_id")
    parts = [f"[{kind}]"] if not mid else [f"[msg {mid}]", f"{kind}"]
    for k in ("outcome", "backend", "winner", "source", "count", "multi", "verified",
              "n_signals", "n_bonds", "defer_reason", "error", "note", "stage", "ticker"):
        if fields.get(k) not in (None, "", [], {}):
            # 🔴 БЕЗ ОБРЕЗКИ (правило AGENTS.md «НИЧЕГО НЕ ОБРЕЗАТЬ»): здесь сидело
            # `v[:117] + '...'` для стринтов длиннее 120 знаков, и в консоли причина отказа
            # обрывалась на середине (замер 13.10, logs/run_20261013_162933:
            # «[raw] error=… Read timed ou...»). JSONL и так лежит целиком, но смотреть
            # прогон человек должен на то же самое, что видит модель.
            parts.append(f"{k}={fields[k]}")
    return "      " + " ".join(str(p) for p in parts)


def decision(_msg_id, /, **fields):
    """Итог по сообщению (или одному его проходу): чем извлекали, что получилось."""
    event("decision", msg_id=_msg_id, **fields)


def raw(_backend, _msg_id, _text, parsed_ok=None, **fields):
    """ПОЛНЫЙ сырой ответ модели без обрезки — главный артефакт для разбора ошибок."""
    if not config.LOG_RAW:
        return
    model = fields.pop("model", None)
    kw = {"stage": fields.pop("stage", None) or _backend, "model": model,
          "answer_backend": _backend, "parsed_ok": parsed_ok, "text": _text}
    if _msg_id is not None:
        kw["msg_id"] = _msg_id
    kw.update({k: v for k, v in fields.items() if v is not None})
    event("raw", **kw)


def vprint(*args):
    """Дополнительная подробность (LOG_VERBOSE=1 по умолчанию)."""
    if config.LOG_VERBOSE:
        print(*args, flush=True)


def error(msg_id=None, exc=None, **fields):
    """Падение с трейсбеком — в JSONL целиком."""
    tb = ""
    if exc is not None:
        tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    elif sys.exc_info()[0] is not None:
        tb = traceback.format_exc()
    event("error", msg_id=msg_id, error=str(fields.pop("error", None) or
          (f"{type(exc).__name__}: {exc}" if exc else "")), traceback_txt=tb, **fields)


def finish(status="ok", **fields):
    """Закрыть журнал: событие run_end + flush + восстановление консоли.
    _stem остаётся живым, чтобы log_path()/jsonl_path() печатались и после закрытия."""
    global _out, _jsonl, _console, _console_err, _active
    with _lock:
        # недпечатанный хвост tee-нитей не должен потеряться при закрытии журнала
        for tee in (sys.stdout, sys.stderr):
            if isinstance(tee, _Tee):
                try:
                    tee.flush()
                except Exception:
                    pass
        if _jsonl is not None and not _jsonl.closed:
            dur = None
            if _started_at:
                dur = round((datetime.now() - _started_at).total_seconds(), 1)
            event("run_end", stem=_stem, status=status, duration_sec=dur, **fields)
        for name in ("_jsonl", "_out"):
            fh = globals()[name]
            if fh is not None and not fh.closed:
                try:
                    fh.flush()
                    fh.close()
                except Exception:
                    pass
        globals()["_jsonl"] = None
        globals()["_out"] = None
        _active = False
        if _console is not None:
            try:
                sys.stdout, sys.stderr = _console, _console_err
            except Exception:
                pass
            _console = _console_err = None


def runs(limit=None):
    """Стебли прогонов, новые-first (для replay)."""
    d = config.LOG_DIR
    if not os.path.isdir(d):
        return []
    stems = sorted({f[:-6] for f in os.listdir(d) if f.endswith(".jsonl")}, reverse=True)
    return stems[:limit] if limit else stems


def read_events(stem=None):
    """События одного прогона (по умолчанию — LATEST)."""
    stem = stem or latest_stem()
    if not stem:
        return []
    p = os.path.join(config.LOG_DIR, f"{stem}.jsonl")
    if not os.path.exists(p):
        return []
    out = []
    with open(p, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                # строка могла лечь в момент обрыва процесса — терпимо, идём дальше
                continue
    return out


def read_run_marker(stem):
    p = os.path.join(config.LOG_DIR, f"{stem}.run")
    if not os.path.exists(p):
        return {}
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def latest_stem():
    p = os.path.join(config.LOG_DIR, "LATEST")
    if not os.path.exists(p):
        return None
    try:
        with open(p, encoding="utf-8") as f:
            s = f.read().strip()
        return s if os.path.exists(os.path.join(config.LOG_DIR, f"{s}.jsonl")) else None
    except Exception:
        return None
