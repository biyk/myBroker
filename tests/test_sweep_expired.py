"""Регрессия на снос просроченных линий (problems.md §1.2, журнал — §1.4).

Болезнь: `apply_price_rules()` выходил из функции до капа, если цена ничего не пробила,
а `_enforce_limit()` (где просроченные уходят первыми) вызывался только в той ветке.
Итог: мёртвые строки копились вечно. И это не косметика — индикатор считает
`active_lines = math.min(#Levels, MAX_LINES)` по всем строкам, включая мёртвые, поэтому
просроченная линия, вставшая в таблице раньше `MAX_LINES`-й, не рисует живую.

Проверки A и B красные БЕЗ фикса: A — живой уровень лежит за `MAX_LINES` и `sweep_expired`
его подтягивает; B — файл под капом, `_enforce_limit` там нечего делать, и только снос
выносит мёртвые строки.

Проверки D и M красные БЕЗ журнала: снятая линия (снос, достигнутый зелёный, вытеснение
капом) обязана оставаться в `history.log` исходной строкой — включая табы внутри неё.

Запуск:  $env:PYTHONIOENCODING='utf-8'; python temp/test_sweep_expired.py
Код возврата 0 — всё зелёное; 1 — есть упавшие проверки.
"""
import os
import shutil
import sys
import tempfile
from datetime import date, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from lib import config, metrics, targets  # noqa: E402

FAILED = []


def check(cond, msg):
    print(("  ✓ " if cond else "  ✗ ") + msg, flush=True)
    if not cond:
        FAILED.append(msg)


def say(msg):
    print(msg, flush=True)


def dnum(days):
    """Дата today+days в формате QUIK (20260928)."""
    return int((date.today() + timedelta(days=days)).strftime("%Y%m%d"))


WORK = tempfile.mkdtemp(prefix="sweep_test_", dir=os.path.join(ROOT, "temp"))
config.TARGETS_DIR = os.path.join(WORK, "TARGETS")
config.TEMP_DIR = os.path.join(WORK, "temp")
config.LOCK_FILE = os.path.join(WORK, "working.json.lock")
os.makedirs(config.TARGETS_DIR, exist_ok=True)
os.makedirs(config.TEMP_DIR, exist_ok=True)


def build(ticker, specs, cap=10, eol="\r\n"):
    """specs: [(level, color, ds, de, sid)] — файл из боевого шаблона с заданным капом.
    `de=None` — бессрочная линия (её сносить нельзя в принципе)."""
    targets.create_if_missing(ticker)
    fp = targets._path(ticker)
    lines, real_eol = targets._read_lines(fp)
    lines = [l.replace("local MAX_LINES = 10", f"local MAX_LINES = {cap}") for l in lines]
    for level, color, ds, de, sid in specs:
        lines = targets._insert_before_close(lines, targets._fmt_line(level, color, ds, de, sid))
    targets._write_lines(fp, lines, real_eol if eol is None else eol)
    return fp


def read(fp):
    return targets._read_text(fp)


def levels_of(fp):
    return [p for p in (targets._parse_line(l) for l in read(fp).splitlines()) if p]


def drawn_indices(fp, cap):
    """Сколько строк таблицы реально доезжает до индикатора: `min(#Levels, MAX_LINES)`."""
    n = len(levels_of(fp))
    return min(n, cap)


def drawn_levels(fp, cap):
    """Уровни, которые индикатор настроит линиями: первые `min(#Levels, MAX_LINES)` строк
    таблицы — ровно так, как в шаблоне устроены `line_settings` и `OnCalculate`."""
    return [p["level"] for p in levels_of(fp)[:drawn_indices(fp, cap)]]


say("=== A. живой уровень за MAX_LINES из-за мёртвых строк (главный кейс §1.2)")
# 6 просроченных + 6 живых при капе 10: живой номер 11 и 12 индикатор не рисует
fp = build("TESTA", [(100 + i, targets.GREEN, dnum(-400), dnum(-100), None) for i in range(6)]
                  + [(200 + i, targets.GREEN, dnum(-10), dnum(200), None) for i in range(6)], cap=10)
before = levels_of(fp)
check(len(before) == 12, f"в файле 12 линий, из них 6 мёртвых (факт {len(before)})")
check(drawn_indices(fp, 10) == 10, "до сноса: рисуется 10 строк из 12")
check(204 not in drawn_levels(fp, 10) and 205 not in drawn_levels(fp, 10),
      "до сноса: живые уровни 204 и 205 индикатор не рисует вовсе")
gone = targets.sweep_expired("TESTA")
check(len(gone) == 6, f"снесено ровно 6 просроченных (факт {len(gone)})")
after = levels_of(fp)
check(len(after) == 6, f"в файле осталось 6 живых (факт {len(after)})")
check(drawn_indices(fp, 10) == 6, "после сноса все живые внутри MAX_LINES")
check({p["level"] for p in after} == {200 + i for i in range(6)},
      "живые уровни не пострадали и не перемешались")
check(set(drawn_levels(fp, 10)) == {200 + i for i in range(6)},
      "после сноса все шесть живых уровней доезжают до индикатора")
check("local MAX_LINES = 10" in read(fp), "кап в файле не изменён")

say("=== B. файл под капом: `_enforce_limit` бессилен, снос работает")
fp = build("TESTB", [(50, targets.GREEN, dnum(-30), dnum(-1), "111-1"),
                     (60, targets.RED, dnum(-30), dnum(-1), None),
                     (70, targets.GREEN, dnum(-5), dnum(300), "222-1")], cap=10)
kept, limit_removed = targets._enforce_limit(read(fp).splitlines(), 10)
check(len(limit_removed) == 0, "без переполнения `_enforce_limit` не снимает ничего (эталон болячки)")
check(len(read(fp).splitlines()) == len(kept), "и файл остался как был")
gone = targets.sweep_expired("TESTB")
check(len(gone) == 2, f"снос убрал 2 просроченные даже под капом (факт {len(gone)})")
check(len(levels_of(fp)) == 1, "живая линия 70 осталась одна")

say("=== C. apply_price_rules чистит, даже когда цель не достигнута")
fp = build("TESTC", [(900, targets.RED, dnum(-40), dnum(-20), None),
                     (950, targets.GREEN, dnum(-40), dnum(-20), "333-1"),
                     (1000, targets.GREEN, dnum(-3), dnum(300), "444-1")], cap=10)
res = targets.apply_price_rules("TESTC", 1000.0, "long")   # цена ниже таргета: hit пустой
check(res["closed"] == [], "достигнутых зелёных нет (`hit` пустой)")
check(len(res["swept"]) == 2, f"но просроченные вынесены: swept={res['swept']}")
check(len(levels_of(fp)) == 1, "в файле осталась только живая линия 1000")
res2 = targets.apply_price_rules("TESTC", 1000.0, "long")
check(res2["swept"] == [] and res2["closed"] == [],
      "повторный вызов ничего не выносит и не переписывает файл")

say("=== D. журнал history.log: снятая строка возвращается байт в байт")
hist = os.path.join(config.TARGETS_DIR, "history.log")
check(os.path.exists(hist), "history.log создан")
lines_hist = read(hist).splitlines()
check(len(lines_hist) >= 10, f"в журнале {len(lines_hist)} записей (по одной на снятую линию)")
row = [l for l in lines_hist if "\tTESTB\t" in l]
check(len(row) == 2, f"TESTB представил обе снятые линии ({len(row)} строк)")
fields = row[0].split("\t")
check(len(fields) == 8, f"8 полей: {fields}")
check(fields[7].startswith("{ level =") or "level =" in fields[7],
      "последнее поле — исходная строка таблицы целиком")
check(fields[6] == "111-1", f"sid сохранён: {fields[6]}")
unmarked = [l for l in lines_hist if "\tTESTB\t" in l and "без_метки" in l]
check(len(unmarked) == 1, "линия без метки помечена `без_метки`, а не молча потеряна")

fp = build("TESTD", [(1000, targets.GREEN, dnum(-40), dnum(-30), "555-1")], cap=10)
origin = [l for l in read(fp).splitlines() if "level = 1000" in l][0]
targets.sweep_expired("TESTD")
restored = [l.split("\t")[-1] for l in read(hist).splitlines() if "\tTESTD\t" in l]
check(restored and restored[0] == origin.strip(),
      "снятую строку можно вставить в файл дословно (байт в байт)")
check(len(levels_of(fp)) == 0, "и в самом файле линий больше нет")

say("=== E. бессрочные линии и комментарии шаблона не трогаются")
fp = build("TESTE", [(777, targets.GREEN, dnum(-500), None, "666-1")], cap=10)
before_bytes = read(fp)
check(targets.sweep_expired("TESTE") == [], "линия без `date_end` не сносится")
check(read(fp) == before_bytes, "и файл не переписывается вообще")
check("Индикатор: TARGET_TESTE" in read(fp), "шаблон (комментарии, функции) цел")

say("=== F. идемпотентность и dry-run")
fp = build("TESTF", [(10, targets.RED, dnum(-70), dnum(-7), None),
                     (20, targets.GREEN, dnum(-70), dnum(-7), None)], cap=10)
plan = targets.sweep_expired("TESTF", dry_run=True)
check(len(plan) == 2, "dry-run показывает, что будет снято")
check(len(levels_of(fp)) == 2, "dry-run не трогает файл")
check(len([l for l in read(hist).splitlines() if "\tTESTF\t" in l]) == 0,
      "dry-run не пишет в журнал")
hist_before = len(read(hist).splitlines())
m_before = metrics.get("target_expired_swept", 0)
targets.sweep_expired("TESTF")
check(metrics.get("target_expired_swept", 0) - m_before == 2,
      "метрика `target_expired_swept` выросла ровно на 2")
check(len(read(hist).splitlines()) - hist_before == 2, "в журнал дописано ровно 2 строки")
m_after = metrics.get("target_expired_swept", 0)
bytes_after = read(fp)
targets.sweep_expired("TESTF")
check(metrics.get("target_expired_swept", 0) == m_after, "повторный снос метрику не двигает")
check(read(fp) == bytes_after, "повторный снос файл не трогает")

say("=== G. окончания строк сохраняются")
for ticker, eol in (("TESTG_CRLF", "\r\n"), ("TESTG_LF", "\n")):
    fp = build(ticker, [(5, targets.RED, dnum(-70), dnum(-7), None),
                        (6, targets.GREEN, dnum(-70), dnum(70), None)], cap=10, eol=eol)
    targets.sweep_expired(ticker)
    raw = read(fp)
    crlf = raw.count("\r\n")
    lf_only = raw.count("\n") - crlf
    if eol == "\r\n":
        check(crlf > 0 and lf_only == 0, f"{ticker}: файл остался CRLF")
    else:
        check(crlf == 0 and lf_only > 0, f"{ticker}: файл остался LF")
    check("\r\r\n" not in raw, f"{ticker}: двойных переводов не появилось")

say("=== H. sweep_all по каталогу")
build("TESTH", [(1, targets.RED, dnum(-70), dnum(-7), None)], cap=10)
plan = targets.sweep_all(dry_run=True)
check(set(plan) == {"TESTH"}, f"dry-run по каталогу нашёл только TESTH (факт {sorted(plan)})")
n_before = sum(len(f) for f in plan.values())
done = targets.sweep_all()
check(sum(len(f) for f in done.values()) == n_before, "боевой проход снёс столько же, сколько обещал")
check(targets.sweep_all() == {}, "второй проход по каталогу пуст: чистить нечего")

say("=== I. инвариант: после сноса просроченных не остаётся нигде")
today = int(date.today().strftime("%Y%m%d"))
left = 0
for name in os.listdir(config.TARGETS_DIR):
    if not name.endswith(".lua"):
        continue
    for p in levels_of(os.path.join(config.TARGETS_DIR, name)):
        if (p["de"] or 99999999) < today:
            left += 1
check(left == 0, f"в тестовом каталоге не осталось ни одной просроченной линии (факт {left})")

say("=== J. CLI: python -m lib.targets")
import subprocess  # noqa: E402

r = subprocess.run([sys.executable, "-m", "lib.targets", "--sweep-all", "--dry-run"],
                   cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace")
check(r.returncode == 0, f"сухой прогон завершился нулём (код {r.returncode})")
check("просроченных" in (r.stdout or "") + (r.stderr or ""), "CLI печатает разбивку по файлам")
r2 = subprocess.run([sys.executable, "-m", "lib.targets"],
                    cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace")
check(r2.returncode == 2, f"без аргументов — подсказка и код 2 (код {r2.returncode})")

say("=== K. доказательство красноты: со старым поведением (снос заглушён) файл не меняется")
SPECS = ([(10 + i, targets.RED, dnum(-400), dnum(-100), None) for i in range(6)]
         + [(100 + i, targets.GREEN, dnum(-10), dnum(200), None) for i in range(6)])
fp_old = build("TESTK_OLD", SPECS, cap=10)
fp_new = build("TESTK_NEW", SPECS, cap=10)
_real = targets._drop_expired
targets._drop_expired = lambda lines, today=None: (list(lines), [])   # как было до фикса
try:
    res_old = targets.apply_price_rules("TESTK_OLD", 5.0, "long")
finally:
    targets._drop_expired = _real
res_new = targets.apply_price_rules("TESTK_NEW", 5.0, "long")
check(res_old["closed"] == [] and res_old["swept"] == [],
      "старое поведение: целей не достигнуто, снесено ничего — выход раньше капа")
check(len(levels_of(fp_old)) == 12, "и файл остался с 12 линиями, включая 6 мёртвых")
check(104 not in drawn_levels(fp_old, 10) and 105 not in drawn_levels(fp_old, 10),
      "старое поведение: живые 104 и 105 так и не рисуются")
check(res_new["swept"] and len(levels_of(fp_new)) == 6, "фикс: тот же вход — 6 живых вместо 12")
check(set(drawn_levels(fp_new, 10)) == {100 + i for i in range(6)},
      "фикс: все живые уровни снова видны в индикаторе")

say("=== L. достигнутый зелёный тоже уходит в журнал с исходной строкой (§1.4)")
fp = build("TESTL", [(3000, targets.GREEN, dnum(-30), dnum(300), "777-1")], cap=10)
resl = targets.apply_price_rules("TESTL", 3500.0, "long")
check(resl["closed"] == [3000.0], "таргет 3000 достигнут и снят")
rows = [l.split("\t") for l in read(hist).splitlines() if "\tTESTL\t" in l]
check(len(rows) == 1, f"в журнале ровно одна запись по TESTL (факт {len(rows)})")
check(rows and rows[0][1] == "цель_достигнута", "событие названо по-человечески")
check(rows and rows[0][6] == "777-1", f"sid снятого таргета сохранён (факт {rows[0][6] if rows else '-'})")
check(rows and "level = 3000" in rows[0][7] and "auto sid=777-1" in rows[0][7],
      "исходная строка таблицы лежит в журнале дословно")
stop_rows = [l for l in read(fp).splitlines() if "стоп_правило" in l]
check(len(stop_rows) == 1, "а в файле на его месте защитный красный по правилу")

say("=== M. вытеснение капом уходит в журнал с исходной строкой (§1.4)")
# Шесть ручных линий при капе 5: добавление седьмой обязано вытеснить край диапазона.
# До 2026-09-28 это был единственный путь, где уровень исчезал совсем без следа
# (так потеряли ручные X5 3000/3603/1691.55): печаталось в stdout и уходило в метрику,
# а строку никто не сохранял.
specs = [(100 * i, targets.RED, dnum(-30), dnum(300), None) for i in range(1, 7)]
fp = build("TESTM", specs, cap=5)
raw_lines = read(fp).splitlines()
# Одна строка с ТАБОМ внутри (боевые файлы выравнивают поля табами): журнал обязан
# сохранить её целиком, а читатели должны брать split("\t", 7), а не split("\t")[7].
for idx, l in enumerate(raw_lines):
    if "level = 600" in l:
        raw_lines[idx] = l.replace("date_start", "\tdate_start", 1)
targets._write_lines(fp, raw_lines, "\r\n")
origin600 = [l for l in raw_lines if "level = 600" in l][0]
before_m = len([l for l in read(hist).splitlines() if "\tTESTM\t" in l])
added = targets.add_levels("TESTM", [(650, targets.GREEN, dnum(-1), dnum(300), "999-1")])
rows_m = [l.split("\t", 7) for l in read(hist).splitlines() if "\tTESTM\t" in l]
check(len(added) == 1, "новая линия выложена")
check(len(levels_of(fp)) == 5, "кап файла соблюдён (5 линий)")
check(len(rows_m) - before_m == 2, f"вытеснение записано в журнал: 2 линии (факт {len(rows_m) - before_m})")
check(all(r[1].startswith("вытеснено_капом") for r in rows_m[before_m:]),
      f"событие названо по-человечески с причиной (факт {[r[1] for r in rows_m[before_m:]]})")
check(any("ручная, край" in r[1] for r in rows_m[before_m:]),
      "причина снятия «ручная, край» видна в журнале")
tab_rows = [r for r in rows_m[before_m:] if "\t" in r[7]]
check(len(tab_rows) == 1, "исходная строка с табом дошла до журнала не испорченная")
check(tab_rows and tab_rows[0][7] == origin600.strip(),
      "и восстанавливается байт в байт (с табуляцией внутри)")
check(tab_rows and targets._parse_line(tab_rows[0][7])["level"] == float(tab_rows[0][3]),
      "уровень из журнала совпадает с уровнем строки: строка не обрезана")
check(600.0 not in {p["level"] for p in levels_of(fp)},
      "вытесненную линию в файле действительно нет")

shutil.rmtree(WORK, ignore_errors=True)
say("")
say(f"падений: {len(FAILED)}")
for f in FAILED:
    say("  ✗ " + f)
sys.exit(1 if FAILED else 0)
