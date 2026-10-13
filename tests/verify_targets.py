"""Проверка TARGETS после починки:
  * ни один HEAD-уровень не потерян (ручные данные — самое дорогое, что есть); исключение —
    снятие, оставивший след в `TARGETS/history.log` (§1.2/§1.4): просроченная линия,
    достигнутая цель и вытеснение капом АВТО-линии. Вытеснение РУЧНОЙ линии капом
    красное всегда — именно так и потеряли X5 3000/3603;
  * не осталось уровней round(цена×0.9 / ×1.1), которые НЕ помечены как правило
    (`-- auto sid=… стоп_правило_90%`) и не являются числом из working.json —
    стопа «из головы» больше нет, но стопа по правилу это не портит;
  * «золото» (4650/4680) ушло из TARGET_UGLD.lua;
  * файл структурно цел: скобки сбалансированы, таблица Levels закрыта, окончания CRLF."""
import json
import os
import subprocess
import sys
from datetime import date

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

from lib import targets, tickers  # noqa: E402


def num(v):
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return round(float(v), 2)
    if isinstance(v, str):
        s = v.strip().replace("\u00a0", "").replace(" ", "").replace(",", ".")
        try:
            return round(float(s), 2)
        except ValueError:
            return None
    return None


def price_of(ticker):
    cand = sorted(f for f in os.listdir("price_cache") if f.startswith(ticker + "_"))
    if not cand:
        return None
    with open(os.path.join("price_cache", cand[-1]), encoding="utf-8") as f:
        return json.load(f).get("price")


if os.path.exists("working.json"):
    with open("working.json", encoding="utf-8") as f:
        signals = json.load(f).get("signals", [])
else:
    print("⚠️ working.json нет — белые списки чисел пусты, проверка по origin пропущена")
    signals = []

# числа, которые сигналы вправе содержать в своих файлах (sid -> (ticker, {уровни}))
allowed = {}
for s in signals:
    t, _ = tickers.resolve_verbose(s.get("name") or "", s.get("ticker") or "")
    if not t:
        continue
    nums = {v for v in (num(s.get("target")), num(s.get("stop")),
                        num(s.get("target_pct"))) if v is not None}
    price = price_of(t)
    if price and num(s.get("target_pct")) is not None:
        sign = -1 if (s.get("direction") or "").lower() == "short" else 1
        nums.add(round(price * (1 + sign * num(s.get("target_pct")) / 100), 2))
    allowed.setdefault(t, set()).update(nums)

bad = 0
swept_ok = []

# Журнал снятых уровней (`TARGETS/history.log`): `sweep_expired`, достигнутая цель и
# вытеснение кладут туда исходную строку дословно. Нужен, чтобы проверка «не потеряны ли
# уровни из HEAD» не превратилась в ложняк после законного снятия — и осталась красной,
# если уровень исчез молча (§1.4: именно так выглядело вытеснение ручных X5 3000/3603).
# Храним ПРИЧИНЫ, а не только факт: «снято» ≠ «снято легально».
JOURNAL = {}
JPATH = os.path.join("TARGETS", "history.log")
if os.path.exists(JPATH):
    with open(JPATH, encoding="utf-8", newline="") as f:
        for row in f:
            parts = row.rstrip("\r\n").split("\t", 7)
            if len(parts) >= 7:
                try:
                    level = round(float(parts[3]), 2)
                except ValueError:
                    continue
                JOURNAL.setdefault((parts[2], level), set()).add(parts[1])
    print(f"журнал снятых уровней: {JPATH} ({len(JOURNAL)} записей)")
else:
    print("журнал снятых уровней НЕ найден — любой снос будет считаться потерей")


def removal_is_legal(ticker, p, today):
    """Законно ли, что уровня из HEAD нет в файле: только если снятие оставило след в
    журнале И причина снятия допустима. Молчаливое исчезновение — красное всегда."""
    reasons = JOURNAL.get((ticker, round(p["level"], 2)))
    if not reasons:
        return False
    for reason in reasons:
        # снос просроченного и достигнутая цель — штатные события, ручную линию тоже
        if reason.startswith(("sweep_expired", "просрочен", "цель_достигнута")):
            return True
        if p["de"] and p["de"] < today:
            return True
        if reason.startswith("вытеснено_капом"):
            # кап снимает край диапазона: среди `-- auto sid=` — легально, РУЧНУЮ строку
            # кап съедать не вправе (метрика `target_limit_manual_dropped` это сигнал,
            # а не разрешение молча потерять данные)
            inside = reason[reason.find("(") + 1:reason.find(")")] if "(" in reason else ""
            if inside.startswith(("авто", "свежая линия")):
                return True
    return False

for fn in sorted(os.listdir("TARGETS")):
    if not fn.endswith(".lua"):
        continue
    ticker = fn[len("TARGET_"):-len(".lua")]
    fp = os.path.join("TARGETS", fn)
    with open(fp, "rb") as f:
        raw = f.read()
    cur_lines = raw.decode("utf-8", "replace").splitlines()
    cur = [p for p in (targets._parse_line(l) for l in cur_lines) if p]
    levels = [p["level"] for p in cur]
    problems = []

    if raw.count(b"{") != raw.count(b"}"):
        problems.append(f"скобки не сбалансированы ({raw.count(b'{')} / {raw.count(b'}')})")
    n_crlf = raw.count(b"\r\n")
    n_lf = raw.count(b"\n") - n_crlf
    if n_crlf and n_lf:
        # вот это настоящая поломка: дописчик поставил строку с чужими окончаниями
        problems.append(f"смешанные окончания в одном файле: CRLF={n_crlf}, LF={n_lf}")
    if not any(l.strip() == "}" for l in cur_lines):
        problems.append("не найдено закрытие таблицы Levels")

    # кап — ИЗ ФАЙЛА: сколько показывает индикатор, столько и должно остаться.
    # просроченные (`date_end < сегодня`) индикатор не рисует, поэтому в кап не входят
    today = int(date.today().strftime("%Y%m%d"))
    cap = targets.file_max_lines(ticker)
    expired = [p for p in cur if p["de"] and p["de"] < today]
    active = len(levels) - len(expired)
    if active > cap:
        problems.append(f"поверх капа файла: активных {active} > MAX_LINES={cap} "
                        f"(всего {len(levels)}, просроченных {len(expired)})")

    # ВАЖНО: внутри git пути всегда через `/`, даже на Windows. С `os.path.join` получался
    # `TARGETS\TARGET_X5.lua`, на который git отвечает «exists on disk, but not in HEAD» —
    # и вся проверка «не потеряны ли уровни» молча не выполнялась ни разу.
    gitpath = "TARGETS/" + fn
    r = subprocess.run(["git", "show", f"HEAD:{gitpath}"], capture_output=True)
    if not r.returncode:
        head = [p for p in (targets._parse_line(l) for l in
                            r.stdout.decode("utf-8", "replace").splitlines()) if p]
        missing = [p for p in head if p["level"] not in levels]
        # легальное снятие: уровень исчез НЕ молча — в журнале есть его исходная строка,
        # и причина снятия допустима (просрочено / цель достигнута / авто вытеснено капом)
        swept = [p["level"] for p in missing if removal_is_legal(ticker, p, today)]
        lost = [p["level"] for p in missing if p["level"] not in swept]
        if swept:
            swept_ok.append((ticker, swept))
        if lost:
            problems.append(f"ПОТЕРЯНЫ уровни из HEAD: {lost}")

    price = price_of(ticker)
    if price:
        # защитный стоп по правилу владельца легален и помечен в строке — не считаем его выдумкой
        rule = set()
        for line in cur_lines:
            p = targets._parse_line(line)
            if p and "стоп_правило" in line:
                rule.add(p["level"])
        fake = [lv for lv in levels
                if min(abs(lv - round(price * 0.9, 2)), abs(lv - round(price * 1.1, 2))) < 0.005
                and not any(abs(lv - a) < 0.005 for a in allowed.get(ticker, set()) | rule)]
        if fake:
            problems.append(f"уровни-близнецы {price}×0.9/×1.1 БЕЗ метки `стоп_правило`: {fake}")
    if ticker == "UGLD" and any(lv > 100 for lv in levels):
        problems.append(f"в файле ЮГК остались уровни металла: {levels}")

    if problems:
        bad += 1
    n_auto = sum(1 for p in cur if p["auto"])
    n_rule = sum(1 for l in cur_lines if "стоп_правило" in l)
    print(f"{fn:24} уровней={len(levels):2} акт={active:2}/{cap:<2} проср={len(expired):2} "
          f"auto={n_auto:2} правило={n_rule:2} "
          f"{'OK' if not problems else '✗ ' + '; '.join(problems)}")

print(f"\nфайлов с проблемами: {bad}")
if swept_ok:
    n = sum(len(v) for _t, v in swept_ok)
    print(f"по журналу `history.log` признано законно снесённым (не потеряно): {n} "
          f"уровней в {len(swept_ok)} файлах")
sys.exit(1 if bad else 0)
