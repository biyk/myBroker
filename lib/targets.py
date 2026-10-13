"""Управление TARGETS/TARGET_<TICKER>.lua: дедупликация, кап линий, защита от перезаписи.
Существующий файл правится точечно (вставка/удаление строк Levels), новый — только из шаблона.

🔴 Происхождение строки помечено в самом файле: `-- auto sid=<msg-sid>`. Без метки строка
считается ручной. Вытеснение при переполнении: первыми уходят просроченные (`date_end` в прошлом — индикатор их всё равно не рисует), потом края диапазона значений: сначала среди помеченных auto, затем, если живых всё ещё больше капа, и среди ручных. Ручные уровни не «неприкосновенны» — неприкосновенен кап: QUIK показывает `MAX_LINES` линий, и лишний уровень просто не виден.

ОДНО ПРАВИЛО НА ОБА ПУТИ. Логика «достигнутый зелёный снять + защитный красный стоп» и
«при переполнении снять min и max» раньше жила только в check_signal.py, а пайплайн имел свою,
и они разъехались. Теперь обе несут здесь: `apply_price_rules()` (стоп-лосс по правилу
владельца: лонг 90% цены, шорт 110%) и `_enforce_limit()` (кап читается из `local MAX_LINES = N`
самого файла; первыми уходят просроченные, затем края диапазона значений). Метка `-- auto sid=`
остаётся provenance: она больше не «право выжить», но именно по ней видно, что линию выложил
автомат, и такие строки уходят первыми.

СНОС ПРОСРОЧЕННЫХ (`sweep_expired`, `sweep_all`) — отдельно от капа: индикатор считает
`#Levels` по всем строкам, поэтому мёртвая линия с `date_end` в прошлом, стоящая в таблице
раньше `MAX_LINES`-й, не рисует живую. Снятая строка уходит в `TARGETS/history.log` целиком,
вместе с исходным текстом, — вернуть её можно байт в байт."""
import os
import re
import sys
import time
from datetime import date, datetime, timedelta

from . import config, fslock, metrics

GREEN = (0, 200, 0)
RED = (255, 0, 0)
DEFAULT_MAX_LINES = 10      # fallback, если в файле нет строки `local MAX_LINES = N`
# §1.6: Mёртвый алиас `MAX_LINES = DEFAULT_MAX_LINES` удалён — имя было публичным,
# и следующий, кто напишет `targets.MAX_LINES`, тихо вернётся к глобальной десятке
# вместо реального капа из файла (`file_max_lines`). Реальный источник истины —
# `local MAX_LINES = N` в каждом файле; `DEFAULT_MAX_LINES` — только fallback.
MAX_LINES_RE = re.compile(r"local\s+MAX_LINES\s*=\s*(\d+)")
# Правило владельца (из check_signal.py): защитный стоп = 90% цены для лонга, 110% для шорта.
STOP_RULE = {"long": 0.9, "short": 1.1}
# Windows: os.replace не может перезаписать файл, который в эту секунду открыт читателем
# (и `open()` на чтение падает с PermissionError, когда писатель в эту секунду подменяет
# файл). 🔴 БЮДЖЕТ ПОВТОРА — ПО ВРЕМЕНИ, а не по числу проб (замер 13.10: офлайн-набор
# под нагрузкой терял 15 уровней одного писателя, потому что старые 20 проб по 50мс = 1с
# кончались раньше, чем читатель успевал закрыть ручку). Потолок заведомо меньше
# LOCK_TIMEOUT, поэтому «дожидаться читателя» никогда не превращается в вечное удержание
# чужого замка.
REPLACE_BUDGET_SEC = 10.0
REPLACE_PAUSE = 0.05

AUTO_RE = re.compile(r"--\s*auto\s+sid=(\S+)")

LEVEL_RE = re.compile(
    r"\{\s*level\s*=\s*([\d.]+)\s*,\s*color\s*=\s*RGB\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*\)"
    r"(?:[^}]*date_start\s*=\s*(\d+))?(?:[^}]*date_end\s*=\s*(\d+))?\s*\}"
)

TEMPLATE = """--[[
Индикатор: TARGET_{t}
Универсальные горизонтальные уровни с временными интервалами.
Все линии задаются в таблице Levels. Добавляйте новые строки – и всё работает.
--]]

-- ========== НАСТРОЙКА ЛИНИЙ ==========
local Levels = {{
{lines}}}

-- ========== ВЫЧИСЛЕНИЕ КОНЕЧНЫХ ДАТ ==========
do
    local now = os.date("*t")
    for i, L in ipairs(Levels) do
        if L.date_end and L.date_end >= 20260000 then
            local y = math.floor(L.date_end / 10000)
            local m = math.floor((L.date_end % 10000) / 100)
            local d = L.date_end % 100
            if now.year == y and now.month == m then
                L.date_end = y * 10000 + m * 100 + math.min(now.day, d)
            end
        end
    end
end

-- ========== ФОРМИРОВАНИЕ НАСТРОЕК ИНДИКАТОРА ==========
local MAX_LINES = 10  -- при необходимости измените на большее число
local active_lines = math.min(#Levels, MAX_LINES)

local line_settings = {{}}
for i = 1, active_lines do
    line_settings[i] = {{
        Name = "Level_" .. i,
        Color = Levels[i].color,
        Type = TYPE_LINE,
        Width = 1
    }}
end

Settings = {{
    Name = "TARGET_{t}",
    line = line_settings
}}

-- ========== ФУНКЦИИ ИНДИКАТОРА ==========
function Init()
    return active_lines
end

function OnCalculate(index)
    local raw = T(index)
    local bar_date = nil
    if type(raw) == "number" then
        bar_date = math.floor(raw / 1000000)
    elseif type(raw) == "table" and raw.year then
        bar_date = raw.year * 10000 + raw.month * 100 + raw.day
    end
    if not bar_date then
        return get_nil_values(active_lines)
    end
    local vals = {{}}
    for i = 1, active_lines do
        local L = Levels[i]
        local start_ok = (not L.date_start) or (bar_date >= L.date_start)
        local end_ok   = (not L.date_end)   or (bar_date <= L.date_end)
        vals[i] = (start_ok and end_ok) and L.level or nil
    end
    return unpack_vals(vals, active_lines)
end

-- ========== ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ ==========
function get_nil_values(n)
    if n == 1 then return nil
    elseif n == 2 then return nil, nil
    elseif n == 3 then return nil, nil, nil
    elseif n == 4 then return nil, nil, nil, nil
    elseif n == 5 then return nil, nil, nil, nil, nil
    elseif n == 6 then return nil, nil, nil, nil, nil, nil
    elseif n == 7 then return nil, nil, nil, nil, nil, nil, nil
    elseif n == 8 then return nil, nil, nil, nil, nil, nil, nil, nil
    elseif n == 9 then return nil, nil, nil, nil, nil, nil, nil, nil, nil
    else return nil, nil, nil, nil, nil, nil, nil, nil, nil, nil end
end

function unpack_vals(t, n)
    if n == 1 then return t[1]
    elseif n == 2 then return t[1], t[2]
    elseif n == 3 then return t[1], t[2], t[3]
    elseif n == 4 then return t[1], t[2], t[3], t[4]
    elseif n == 5 then return t[1], t[2], t[3], t[4], t[5]
    elseif n == 6 then return t[1], t[2], t[3], t[4], t[5], t[6]
    elseif n == 7 then return t[1], t[2], t[3], t[4], t[5], t[6], t[7]
    elseif n == 8 then return t[1], t[2], t[3], t[4], t[5], t[6], t[7], t[8]
    elseif n == 9 then return t[1], t[2], t[3], t[4], t[5], t[6], t[7], t[8], t[9]
    else return t[1], t[2], t[3], t[4], t[5], t[6], t[7], t[8], t[9], t[10] end
end
"""


def _fmt_line(level, color, date_start, date_end, sid=None):
    r, g, b = color
    s = f"    {{ level = {level}, color = RGB({r}, {g}, {b})"
    if date_start:
        s += f", date_start = {date_start}"
    if date_end:
        s += f", date_end = {date_end}"
    s += " },"
    if sid:
        s += f" -- auto sid={sid}"
    return s


def _path(ticker):
    return os.path.join(config.TARGETS_DIR, f"TARGET_{ticker}.lua")


def _read_text(fp):
    """Чтение с повтором. На Windows `open()` даёт PermissionError, если в эту секунду
    писатель подменяет файл через `os.replace`. Под локом такие коллизии редки, но читатель
    приходит и из чужого процесса (`verify_targets.py`, редактор, второй прогон).
    🔴 Число проб заменено бюджетом по времени (см. `REPLACE_BUDGET_SEC`)."""
    deadline = time.time() + REPLACE_BUDGET_SEC
    while True:
        try:
            with open(fp, encoding="utf-8", newline="") as f:
                return f.read()
        except PermissionError:
            if time.time() >= deadline:
                metrics.inc("target_read_retries_exhausted")
                raise
            metrics.inc("target_read_retries")
            time.sleep(REPLACE_PAUSE)


def _read_lines(fp):
    """Строки файла + его окончания строк. Жёсткий CRLF при записи уже приносил шум:
    13 файлов TARGETS лежат с LF, а любая правка превращала их в CRLF-диффы.
    Читаем `newline=` пустым, чтобы вернуть ровно то, что было."""
    raw = _read_text(fp)
    return raw.splitlines(), ("\r\n" if "\r\n" in raw else "\n")


def _write_lines(fp, lines, eol):
    """Атомарная запись: temp + os.replace. Процесс, убитый посреди записи, не оставит
    обрезанный файл — для TARGETS это единственный экземпляр ручных уровней, а
    `verify_targets.py` и `check_signal.py` теперь всегда видят целое состояние.

    `newline=""` ОБЯЗАТЕЛЬНО: строки уже склеены нужным `eol`. Если передать newline=`"\r\n"`,
    Python транслирует каждое `\n` в `\r\n` и на выходе получается `\r\r\n`; при следующем
    чтении `splitlines()` разбивает это на две строки, и файл удваивается при каждой правке
    (тест гонки на этом подвёлся до 100 МБ за пять итераций).

    os.replace кратковременно повторяется: на Windows он даёт PermissionError, если в эту
    же секунду читатель (`verify_targets.py`, `levels()`, редактор) держит файл открытым.
    Тихо сливать такую ошибку нельзя, но и валить её на первой миллисекунде незачем.
    🔴 Повтор считается ПО ВРЕМЕНИ (`REPLACE_BUDGET_SEC`), а не числом проб: метрика
    `target_replace_retries` показывает, сколько раз файл реально был занят читателем."""
    tmp = f"{fp}.tmp{os.getpid()}"
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        f.write(eol.join(lines) + eol)
    deadline = time.time() + REPLACE_BUDGET_SEC
    try:
        while True:
            try:
                os.replace(tmp, fp)
                return
            except PermissionError:
                if time.time() >= deadline:
                    metrics.inc("target_replace_retries_exhausted")
                    raise
                metrics.inc("target_replace_retries")
                time.sleep(REPLACE_PAUSE)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def _line_level(line):
    """Уровень из строки; закомментированные строки шаблона (-- ...) игнорируются."""
    p = _parse_line(line)
    return p["level"] if p else None


def _parse_line(line):
    """Строка Levels -> {'level','ds','de','auto'} или None, если это не уровень.
    `auto` — sid сигнала, который выложил линию; None значит строку правили руками."""
    if line.strip().startswith("--"):
        return None
    m = LEVEL_RE.search(line)
    if not m:
        return None
    a = AUTO_RE.search(line)
    return {"level": float(m.group(1)),
            "color": (int(m.group(2)), int(m.group(3)), int(m.group(4))),
            "ds": int(m.group(5)) if m.group(5) else None,
            "de": int(m.group(6)) if m.group(6) else None,
            "auto": a.group(1) if a else None}


def create_if_missing(ticker):
    """Новый файл — строго из шаблона; существующий никогда не перезаписываем.
    Проверка «есть ли файл» и его создание — под тем же локом, что и правка уровней:
    два процесса, одновременно стартовавшие на новый тикер, иначе создали бы файл
    дважды, и второй стёр бы уровни первого."""
    with fslock.FileLock("targets"):
        fp = _path(ticker)
        if os.path.exists(fp):
            return False
        os.makedirs(config.TARGETS_DIR, exist_ok=True)
        _write_lines(fp, TEMPLATE.format(t=ticker, lines="").splitlines(), "\r\n")
        metrics.inc("target_files_created")
        return True


def _insert_before_close(lines, new_line):
    """Вставить строку уровня перед закрывающей скобкой таблицы Levels (первая `}` на своей строке)."""
    for i, line in enumerate(lines):
        if line.strip() == "}":
            lines.insert(i, new_line)
            return lines
    lines.append(new_line)
    return lines


def file_max_lines(ticker):
    """Кап линий берём из самого файла: в шаблонах QUIK-индикатора сидит
    `local MAX_LINES = 10`, и `active_lines = math.min(#Levels, MAX_LINES)` — сколько файл
    показывает, ровно столько и должно оставаться в таблице. Хардкодить 10 в модуле нельзя:
    поднимешь лимит в файле, а пайплайн всё равно будет резать по своему.
    Читатель тоже под локом: на Windows открытая здесь ручка — причина PermissionError для
    писателя, который перезаписывает файл в эту же секунду."""
    fp = _path(ticker)
    with fslock.FileLock("targets"):
        if os.path.exists(fp):
            m = MAX_LINES_RE.search(_read_text(fp))
            if m:
                return int(m.group(1))
    return DEFAULT_MAX_LINES


def _pick_extremes(pool, want):
    """Снять `want` строк с краёв диапазона значений: min, max, второй min, второй max...
    Это ровно то, что делал check_signal.py («удаляются самый нижний и самый верхний»)."""
    ordered = sorted(pool, key=lambda t: t[1]["level"])
    out, lo, hi = [], 0, len(ordered) - 1
    while len(out) < want and lo <= hi:
        out.append(ordered[lo])
        lo += 1
        if len(out) >= want or lo > hi:
            break
        out.append(ordered[hi])
        hi -= 1
    return out


def _enforce_limit(lines, limit=None, protect=(), ticker=None):
    """Жёсткий кап, логика одна на ручной и авто-путь (см. docstring модуля).
    Порядок снятия: 1) просроченные (`date_end` в прошлом — индикатор их не рисует, это
    мёртвый вес, а по min/max они вытеснили бы живые уровни); 2) если живых всё ещё больше
    капа — края диапазона значений: сначала среди помеченных `-- auto sid=`, затем среди
    ручных. `protect` — sid строк, которые выложили прямо сейчас: ради них файл и переписали,
    снимать их первыми абсурдно, но если больше нечего, уйдут и они (кап священнее записи).

    `ticker` — если передан, каждая снятая строка уходит в `history.log` с указанием причины.
    Вытеснение капом — единственное исчезновение уровня, которое раньше не оставляло следов
    (именно так потеряли ручные X5 3000/3603/1691.55): без исходной строки в журнале его
    нечем вернуть, а метрика `target_levels_evicted` фиксирует только факт, но не содержание.
    """
    limit = limit or DEFAULT_MAX_LINES
    protect = {str(s).split()[0] for s in protect if s}
    parsed = [_parse_line(l) for l in lines]
    total = sum(1 for p in parsed if p)
    if total <= limit:
        return lines, []
    today = int(date.today().strftime("%Y%m%d"))
    drop, removed, journal = set(), [], []

    def live(p):
        return (p["de"] or 99999999) >= today

    def fresh(p):
        return bool(p["auto"]) and p["auto"] in protect

    def drop_line(i, p, reason):
        """Единственное место, где строка уходит из файла: здесь же, в том же вызове,
        она попадает в журнал — иначе «снял» и «записал в историю» могут разойтись."""
        drop.add(i)
        removed.append((p["level"], reason))
        journal.append((reason, dict(p, raw=lines[i])))

    expired = [(i, p) for i, p in enumerate(parsed) if p and not live(p) and not fresh(p)]
    expired.sort(key=lambda t: (0 if t[1]["auto"] else 1, t[1]["ds"] or 0))
    for i, p in expired[: total - limit]:
        drop_line(i, p, "просрочен")

    if total - len(drop) > limit:
        alive = [(i, p) for i, p in enumerate(parsed) if p and i not in drop and live(p)]
        steps = (
            ("авто, край", [t for t in alive if t[1]["auto"] and not fresh(t[1])], None),
            ("ручная, край", [t for t in alive if not t[1]["auto"]],
             "target_limit_manual_dropped"),
            ("свежая линия, край", [t for t in alive if fresh(t[1])], None),
        )
        for reason, pool, metric in steps:
            need = total - len(drop) - limit
            if need <= 0 or not pool:
                continue
            picked = _pick_extremes(pool, need)
            if metric:
                metrics.inc(metric, len(picked))
            for i, p in picked:
                drop_line(i, p, reason)

    if ticker and journal:
        by_reason = {}
        for reason, rec in journal:
            by_reason.setdefault(reason, []).append(rec)
        for reason, recs in by_reason.items():
            _log_history(f"вытеснено_капом ({reason})", ticker, recs)

    return [l for i, l in enumerate(lines) if i not in drop], removed


def _history_path():
    """Журнал снятых уровней — `TARGETS/history.log` (append-only, в gitignore). Линия
    исчезает из файла в трёх местах: снос просроченных (`sweep_expired` и `_drop_expired`
    внутри `apply_price_rules`), достигнутый зелёный и вытеснение капом. Все три обязаны
    оставить след, иначе нельзя ответить «куда делась 2091.1» и нечем её вернуть (§1.4)."""
    return os.path.join(config.TARGETS_DIR, "history.log")


def _log_history(event, ticker, records):
    r"""Одна строка на снятую линию: время, событие, тикер, уровень, цвет, даты, sid и
    ИСХОДНАЯ СТРОКА целиком — её можно вставить в файл байт в байт, ничего не додумывая.

    Полей ровно 8, но исходная строка лежит ПОСЛЕДНЕЙ и может содержать свои табы (в
    боевых файлах выравнивание `date_start` сделано табами — пример: снесённая линия
    OZON 3550). Поэтому читатели обязаны брать `line.split("\t", 7)[7]`, а не
    `split("\t")[7]`: второе тихо отрежет середину строки, и «восстановление байт в
    байт» перестанет быть восстановлением."""
    if not records:
        return
    stamp = datetime.now().isoformat(timespec="seconds")
    path = _history_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    # Открытие на дозапись держит файл коротко и не требует лока: лока тут нет, но есть
    # O_APPEND, а строки короче размера буфера — перемешивание двух снятий не испортит файл.
    with open(path, "a", encoding="utf-8", newline="\n") as f:
        for r in records:
            f.write("\t".join([
                stamp, event, ticker, f"{r['level']:g}",
                "%d,%d,%d" % r["color"],
                f"{r['ds'] or '-'}..{r['de'] or '-'}",
                r["auto"] or "без_метки",
                str(r["raw"]).strip(),
            ]) + "\n")


def _drop_expired(lines, today=None):
    """(оставшиеся строки, снятые) — все линии, у которых `date_end` в прошлом.

    Это НЕ про кап, хотя путается с ним легко: `active_lines = math.min(#Levels, MAX_LINES)`
    в индикаторе считает и мёртвые строки, поэтому просроченная линия, занявшая индекс
    <= `MAX_LINES`, закрывает собой живую — та перестаёт рисоваться, хотя с уровнем всё
    в порядке. Отсюда разница с `_enforce_limit()`: там просроченные уходят только когда
    файл уже переполнен, здесь — всегда.

    Линия без `date_end` (`de` is None) бессрочная, её не снимаем никогда; строки шаблона
    (`-- ...`) не парсятся и остаются на месте."""
    today = today or int(date.today().strftime("%Y%m%d"))
    keep, gone = [], []
    for line in lines:
        p = _parse_line(line)
        if p and (p["de"] or 99999999) < today:
            gone.append(dict(p, raw=line))
        else:
            keep.append(line)
    return keep, gone


def sweep_expired(ticker, dry_run=False):
    """Вычистить из файла все просроченные линии — независимо от капа и от того, достигнута
    ли хоть одна цель (§1.2). Возвращает список снятых линий; пустой — если чистить нечего,
    и тогда файл не переписывается вообще (пустой диф тоже стоит денег).

    Снятое уходит в `history.log` ДО записи файла: если что-то пойдёт не так, строку
    возвращают из журнала дословно."""
    fp = _path(ticker)
    if not os.path.exists(fp):
        return []
    with fslock.FileLock("targets"):
        lines, eol = _read_lines(fp)
        keep, gone = _drop_expired(lines)
        if not gone:
            return []
        if dry_run:
            return gone
        _log_history("sweep_expired", ticker, gone)
        _write_lines(fp, keep, eol)
        metrics.inc("target_expired_swept", len(gone))
    return gone


def sweep_all(dry_run=False):
    """Пройти ВСЕ файлы TARGETS: {тикер: [снятые линии]}. Обычный путь (цена/сигнал) чистит
    только тот файл, которого коснулись, а завал в 120 линий одним прогоном не разгребается.
    Возвращает только те файлы, где есть что сносить."""
    out = {}
    if not os.path.isdir(config.TARGETS_DIR):
        return out
    for name in sorted(os.listdir(config.TARGETS_DIR)):
        if not (name.startswith("TARGET_") and name.endswith(".lua")):
            continue
        ticker = name[len("TARGET_"):-len(".lua")]
        gone = sweep_expired(ticker, dry_run=dry_run)
        if gone:
            out[ticker] = gone
    return out


def _cli(argv):
    """python -m lib.targets --sweep-all [--dry-run] | --sweep TICKER [TICKER...] [--dry-run]
    С `--dry-run` не пишется и не сносится ничего — только список того, что будет снято."""
    dry = "--dry-run" in argv
    args = [a for a in argv if a not in ("--dry-run", "--sweep", "--sweep-all")]
    if "--sweep-all" in argv:
        plan = sweep_all(dry_run=True) if dry else sweep_all()
    elif "--sweep" in argv:
        plan = {}
        for t in args:
            got = sweep_expired(t, dry_run=dry)
            if got:
                plan[t] = got
    else:
        print("использование: python -m lib.targets --sweep-all | --sweep TICKER... [--dry-run]")
        return 2
    total = sum(len(v) for v in plan.values())
    word = "ПРОБЕГ, файлы не тронуты" if dry else "СНОС"
    print(f"{word}: просроченных линий {total} в {len(plan)} файлах")
    for t, gone in sorted(plan.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        print(f"  {t:7} {len(gone)}: " + ", ".join(
            f"{g['level']:g}({g['ds']}..{g['de']},"
            + ("auto " + str(g['auto']) if g['auto'] else "без метки") + ")"
            for g in gone))
    if dry:
        print("это --dry-run: ничего не изменено")
    return 0


def _rule_dates():
    """Окно для линии, которой нет в источнике (защитный стоп по правилу): вчера -> +1 год,
    как делал check_signal.py."""
    today = date.today()
    return (int((today - timedelta(days=1)).strftime("%Y%m%d")),
            int((today + timedelta(days=365)).strftime("%Y%m%d")))


def levels(ticker):
    """Разобранные уровни файла: [{'level','color','ds','de','auto'}, ...].
    Публичный доступ — для ручного пути (check_signal.py), чтобы он не переписывал regex.
    Под локом — как и запись: читать надо тот же целый файл, который кто-то пишет."""
    fp = _path(ticker)
    with fslock.FileLock("targets"):
        if not os.path.exists(fp):
            return []
        lines = _read_text(fp).splitlines()
    return [p for p in (_parse_line(l) for l in lines) if p]


def apply_price_rules(ticker, price, direction="long"):
    """Логика реакции на цену — ОДНА функция на оба пути (её раньше умел только check_signal.py):
      - зелёный уровень, который цена уже прошла (`price > level`) = цель достигнута: строка
        снимается, а на её место кладётся защитный красный `цена x 0.9` (для шорта — `x 1.1`);
      - пробитый красный (`price < level`) в файле остаётся: это «режь убыток», индикатор должен
        продолжать показывать линию, а решение принимает человек — функция только возвращает его
        в `breached`, чтобы пайплайн напечатал предупреждение.
    Кап после правки держится тем же `_enforce_limit` с лимитом из файла, а перед ней из
    файла выносятся ВСЕ просроченные линии (`swept`) — и когда достигнутых целей нет тоже.
    Всё чтение-правка-запись — под `fslock.FileLock("targets")`; метрики успеха только
    после атомарной записи. Возвращает {"closed": [...], "stops": [...], "breached": [...],
    "evicted": [...], "swept": [...]}."""
    res = {"closed": [], "stops": [], "breached": [], "evicted": [], "swept": []}
    fp = _path(ticker)
    if price is None or not os.path.exists(fp):
        return res
    with fslock.FileLock("targets"):
        lines, eol = _read_lines(fp)
        # Просроченные выносим здесь, а не только в `_enforce_limit`: пока цена ничего не
        # пробила, до капа дело не доходит вовсе, и мёртвые строки оставались бы в файле
        # вечно, закрывая собой живые уровни (§1.2).
        lines, swept = _drop_expired(lines)
        if swept:
            res["swept"] = [s["level"] for s in swept]
            _log_history("sweep_expired", ticker, swept)

        parsed = [_parse_line(l) for l in lines]
        # §1.3: ключ `{(уровень, цвет)}`, не `{уровень}` — зелёный таргет и
        # красный стоп на одной цене это разные линии; иначе стоп на месте
        # закрытого таргета не ставился (уровень-то «уже есть»)
        hit, existing = [], {(p["level"], p["color"]) for p in parsed if p}
        hit_lines = []
        keep = []
        for i, line in enumerate(lines):
            p = parsed[i]
            if p and p["color"] == GREEN and price > p["level"]:
                hit.append(p["level"])
                hit_lines.append(dict(p, raw=line))
                continue
            if p and p["color"] == RED and price < p["level"]:
                res["breached"].append(p["level"])
            keep.append(line)
        res["closed"] = hit
        if hit:
            # достигнутый таргет уходит из файла совсем — в журнал он обязан попасть вместе
            # с исходной строкой, иначе через неделю нечем ответить «куда делся 2091.1» (§1.4)
            _log_history("цель_достигнута", ticker, hit_lines)
        if not hit and not swept:
            return res

        coef = STOP_RULE.get(direction, STOP_RULE["long"])
        ds, de = _rule_dates()
        mark = f"стоп_правило_{int(round(coef * 100))}%"
        deduped = 0
        for _ in hit:
            stop = round(price * coef, 2)
            if (stop, RED) in existing:
                deduped += 1
                continue
            keep = _insert_before_close(keep, _fmt_line(stop, RED, ds, de, mark))
            existing.add((stop, RED))
            res["stops"].append(stop)

        keep, removed = _enforce_limit(keep, file_max_lines(ticker), protect={mark},
                                       ticker=ticker)
        res["evicted"] = removed
        _write_lines(fp, keep, eol)
        metrics.inc("target_stops_by_rule", len(res["stops"]))
        if swept:
            metrics.inc("target_expired_swept", len(swept))
        if deduped:
            metrics.inc("target_levels_deduped", deduped)
        if removed:
            metrics.inc("target_levels_evicted", len(removed))
    return res


def add_levels(ticker, entries):
    """entries: [(level, color_tuple, date_start, date_end, sid)].
    sid обязателен: он и есть доказательство, откуда линия взялась и можно ли её
    выкидывать при переполнении. Возвращает список добавленных строк.

    read → parse → write целиком под `fslock.FileLock("targets")`: без него ручной
    `check_signal.py` во время прогона пайплайна (или два пайплайна) теряли уровни —
    второй писатель клал свою версию всего файла, и строки первого исчезали молча.
    Метрики успеха — только после атомарной записи, иначе «успех» засчитывался за
    уровни, которые нас перетёрли.

    Просроченные здесь не выносятся намеренно: сразу за `add_levels` в STAGE 2 идёт
    `apply_price_rules()`, который чистит файл — вторая перезапись того же файла на каждый
    сигнал не нужна."""
    create_if_missing(ticker)
    with fslock.FileLock("targets"):
        fp = _path(ticker)
        lines, eol = _read_lines(fp)

        # §1.3: ключ дедупа — (уровень, цвет), а не только уровень.
        # Зелёный таргет и красный стоп на одной цене — две разные линии: слияние
        # их в одну молча теряло направление и дату. Одинаковый (уровень, цвет) из
        # другого sid — тоже дедуп (визуально та же линия на графике, без смысла).
        existing_lc = {(p["level"], p["color"])
                       for p in (_parse_line(l) for l in lines) if p}
        added, deduped_list = [], []
        for level, color, ds, de, sid in entries:
            level = round(float(level), 2)
            if (level, color) in existing_lc:
                deduped_list.append((level, color, sid))
                continue
            new_line = _fmt_line(level, color, ds, de, sid)
            lines = _insert_before_close(lines, new_line)
            added.append(new_line)
            existing_lc.add((level, color))

        if deduped_list:
            metrics.inc("target_levels_deduped", len(deduped_list))
            for lv, clr, sid in deduped_list:
                kind = "таргет" if clr == GREEN else "стоп"
                print(f"      дедуп: {lv} ({kind}) из {sid} — уровень уже есть")

        if not added:
            return []

        limit = file_max_lines(ticker)
        lines, removed = _enforce_limit(lines, limit,
                                    protect={sid for *_x, sid in entries},
                                    ticker=ticker)
        _write_lines(fp, lines, eol)
        metrics.inc("target_levels_added", len(added))
        if removed:
            metrics.inc("target_levels_evicted", len(removed))
            print(f"      кап {limit} (берём из `local MAX_LINES` файла): снято "
                  + ", ".join(f"{lv} ({why})" for lv, why in removed))
    return added


if __name__ == "__main__":
    sys.exit(_cli(sys.argv[1:]))
