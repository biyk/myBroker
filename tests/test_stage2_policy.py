"""Регресс на три решения, принятые 2026-09-28 (всё офлайн, сеть и живые TARGETS не трогаем:
config.TARGETS_DIR / WORKING_FILE / METRICS_FILE переводим в temp/policy_test/):
  1) стоп по правилу владельца (как в check_signal.py): лонг 90% от цены, шорт 110%;
     в файле помечается, что это правило, а не цитата источника;
  2) verified=false в TARGETS не пишет;
  3) кап линий = `local MAX_LINES` из самого файла; первыми уходят просроченные,
     затем края диапазона: сначала помеченные `-- auto sid=`, потом и ручные;
  4) «Золото»/GOLD больше не резолвится в UGLD (чёрный список коммодити);
  5) мусор в полях (dividend-объект, stop='94.8-95.6', direction='neutral') не роняет STAGE 2;
  6) working.json без ключа `meta` (ручная правка/обрезка файла) не ломает каждую запись.
"""
import json
import os
import shutil
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)
sys.stdout.reconfigure(encoding="utf-8")

from lib import config, metrics, prices, stages, targets, working  # noqa: E402

TEST_DIR = "temp/policy_test"
shutil.rmtree(TEST_DIR, ignore_errors=True)
os.makedirs(os.path.join(TEST_DIR, "TARGETS"), exist_ok=True)
config.TARGETS_DIR = os.path.join(TEST_DIR, "TARGETS")
config.WORKING_FILE = os.path.join(TEST_DIR, "working.json")
config.LOCK_FILE = os.path.join(TEST_DIR, "working.json.lock")
config.METRICS_FILE = os.path.join(TEST_DIR, "metrics.json")
config.PRICE_PAUSE = 0                    # MOEX не дёргаем, паузу не спим
prices.fetch_price = lambda ticker: 100.0

FAILS = []


def check(name, cond, detail=""):
    print(f"  {'✓' if cond else '✗'} {name}" + (f"   {detail}" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


def sig(sid, name, ticker="", **kw):
    s = {"sid": sid, "msg_id": sid.split("-")[0], "name": name, "ticker": ticker,
         "direction": "long", "verified": True, "status": "pending",
         "date": "2026-09-20", "horizon": "6 мес"}
    s.update(kw)
    return s


def levels_of(ticker):
    fp = os.path.join(config.TARGETS_DIR, f"TARGET_{ticker}.lua")
    if not os.path.exists(fp):
        return []
    with open(fp, encoding="utf-8") as f:
        return [targets._parse_line(l) for l in f.read().splitlines()
                if targets._parse_line(l)]


def raw(ticker):
    fp = os.path.join(config.TARGETS_DIR, f"TARGET_{ticker}.lua")
    with open(fp, encoding="utf-8") as f:
        return f.read()


def write_levels(ticker, rows):
    """rows: [(level, помечена_ли_она_auto)] — имитируем файл с ручной и авто-историей."""
    targets.create_if_missing(ticker)
    fp = os.path.join(config.TARGETS_DIR, f"TARGET_{ticker}.lua")
    with open(fp, encoding="utf-8") as f:
        lines = f.read().splitlines()
    out = []
    for lv, auto in rows:
        # метка `-- auto sid=` = строка выложена пайплайном; без неё = ручная
        out.append(targets._fmt_line(lv, targets.GREEN, 20260101, 20270101,
                                     f"staryj-{lv}" if auto else None))
    for i, l in enumerate(lines):
        if l.strip() == "}":
            lines[i:i] = out
            break
    with open(fp, "w", encoding="utf-8", newline="\r\n") as f:
        f.write("\n".join(lines) + "\n")


print("=== STAGE 2: политика уровней ===")
signals = [
    sig("1-1", "GAZP", "GAZP", target=120.0),                       # таргет есть, стопа нет
    sig("2-1", "Совкомбанк", "SVCB", target=130.0, verified=False),  # непроверенный
    sig("3-1", "НоваБев Групп", "BELU"),                              # ни одного числа
    sig("4-1", "Золото", "GOLD", target=4650.0),                     # коммодити
    sig("5-1", "ВИ.ру", "VSEH", target=140.0,
        dividend={"min": 7.9, "max": 11.4, "year": 2026}),           # мусор в dividend
    sig("6-1", "X5 Group", "X5", target=2091.1, stop="94.8-95.6",
        direction="neutral"),                                        # мусор в stop/direction
]
with open(config.WORKING_FILE, "w", encoding="utf-8") as f:
    json.dump({"signals": signals, "bonds": [], "processed_msg_ids": []}, f,
              ensure_ascii=False, indent=1)
check("рабочий файл записан без ключа meta (имитация ручной правки)",
      "meta" not in json.load(open(config.WORKING_FILE, encoding="utf-8")))

stages.run_targets_stage()
data = working.load()
by_sid = {s["sid"]: s for s in data["signals"]}

lv = {p["level"]: p for p in levels_of("GAZP")}
check("таргет 120 выложен", 120.0 in lv, list(lv))
check("защитный стоп 90 (100×0.9) выложен", 90.0 in lv, list(lv))
check("в файле видно, что стоп — правило, а не цитата", "стоп_правило_90%" in raw("GAZP"))
check("линия помечена sid", lv.get(120.0, {}).get("auto") == "1-1",
      lv.get(120.0, {}).get("auto"))
check("непроверенный не попал в TARGETS", not levels_of("SVCB"))
check("непроверенный получил статус unverified",
      by_sid["2-1"]["status"] == "unverified", by_sid["2-1"]["status"])
check("сигнал без чисел → done, прогноз на год от даты новости записан",
      by_sid["3-1"]["status"] == "done"
      and {p["level"]: p["color"] for p in levels_of("BELU")} == {100.0: stages.targets.GREEN,
                                                                  90.0: stages.targets.RED},
      [p for p in levels_of("BELU")])
check("«Золото» → unresolved (не UGLD)", by_sid["4-1"]["status"] == "unresolved",
      by_sid["4-1"]["status"])
check("файл TARGET_GOLD.lua не создан",
      not os.path.exists(os.path.join(config.TARGETS_DIR, "TARGET_GOLD.lua")))
check("дивиденд-объект не уронил STAGE 2 (таргет 140 на месте)",
      140.0 in {p["level"] for p in levels_of("VSEH")})
check("стоп-строка '94.8-95.6' проигнорирована, таргет 2091.1 + стоп-правило 90",
      {p["level"] for p in levels_of("X5")} == {2091.1, 90.0},
      [p["level"] for p in levels_of("X5")])
m = metrics
check("метрика stops_by_owner_rule", m.get("stops_by_owner_rule") >= 1,
      m.get("stops_by_owner_rule"))
check("метрика signals_without_levels не выросла (BELU получил прогноз, не пропуск)",
      m.get("signals_without_levels") == 0, m.get("signals_without_levels"))
check("метрика unverified_not_applied", m.get("unverified_not_applied") >= 1)
check("ни одного stage2_signal_errors", m.get("stage2_signal_errors") == 0,
      m.get("stage2_signal_errors"))

print("\n=== вытеснение: просроченные первыми ===")
write_levels("MTLR", [(100 + i, True) for i in range(10)])          # 10 просроченных авто-строк
with open(os.path.join(config.TARGETS_DIR, "TARGET_MTLR.lua"), encoding="utf-8") as f:
    txt = f.read()
txt = txt.replace("date_end = 20270101", "date_end = 20200101")     # все авто — просрочены
with open(os.path.join(config.TARGETS_DIR, "TARGET_MTLR.lua"), "w", encoding="utf-8",
          newline="\r\n") as f:
    f.write(txt)
targets.add_levels("MTLR", [(999.0, targets.GREEN, 20260901, 20270901, "7-7")])
after = {p["level"]: p for p in levels_of("MTLR")}
check("новая линия появилась", 999.0 in after, list(after))
check("самая старая просроченная авто-линия выкинута (100)", 100.0 not in after, list(after))
check("в файле осталось ровно 10 уровней", len(after) == 10, len(after))

write_levels("MOEX", [(i, False) for i in range(11, 22)])   # 11 РУЧНЫХ живых уровней
before = {p["level"] for p in levels_of("MOEX")}
targets.add_levels("MOEX", [(99.0, targets.GREEN, 20260901, 20270901, "8-8")])
after_manual = {p["level"] for p in levels_of("MOEX")}
check("новая линия выложена", 99.0 in after_manual, sorted(after_manual))
check("в файле ровно кап (10)", len(after_manual) == 10, len(after_manual))
check("сняты края диапазона (11 и 21), помеченных auto не было",
      not ({11.0, 21.0} <= after_manual), f"пропали {sorted(before - after_manual)}")
check("середина диапазона осталась", {16.0, 17.0} <= after_manual, sorted(after_manual))
check("метрика снятия ручных сработала",
      metrics.get("target_limit_manual_dropped") >= 1,
      metrics.get("target_limit_manual_dropped"))

print("\n=== кап читается из файла, а не из модуля ===")
fp = os.path.join(config.TARGETS_DIR, "TARGET_MOEX.lua")
with open(fp, encoding="utf-8") as f:
    txt = f.read()
check("в шаблоне файл несёт `local MAX_LINES = 10`", "local MAX_LINES = 10" in txt)
check("file_max_lines берёт кап из файла", targets.file_max_lines("MOEX") == 10,
      targets.file_max_lines("MOEX"))
with open(fp, "w", encoding="utf-8", newline="\r\n") as f:
    f.write(txt.replace("local MAX_LINES = 10", "local MAX_LINES = 15"))
check("подняли кап в файле — file_max_lines видит 15", targets.file_max_lines("MOEX") == 15,
      targets.file_max_lines("MOEX"))
before = {p["level"] for p in levels_of("MOEX")}
targets.add_levels("MOEX", [(88.0, targets.GREEN, 20260901, 20270901, "9-9")])
after = {p["level"] for p in levels_of("MOEX")}
check("под кап 15 новые линии не режутся", before <= after and 88.0 in after,
      sorted(before - after))
check("файла нет — fallback на DEFAULT_MAX_LINES",
      targets.file_max_lines("NOFILE") == targets.DEFAULT_MAX_LINES,
      targets.file_max_lines("NOFILE"))

print("\n=== реакция на цену: общая логика (была только в check_signal.py) ===")
write_levels("LKOH", [(120.0, True), (150.0, True)])    # 120 цена уже прошла, 150 — нет
res = targets.apply_price_rules("LKOH", 130.0, "long")
lv = {p["level"]: p for p in levels_of("LKOH")}
check("достигнутый зелёный 120 снят", 120.0 not in lv, sorted(lv))
check("недостигнутый зелёный 150 на месте", 150.0 in lv, sorted(lv))
check("поставлен защитный красный 117 (130×0.9)", 117.0 in lv, sorted(lv))
check("красный помечен правилом, а не источником",
      lv.get(117.0, {}).get("auto") == "стоп_правило_90%", lv.get(117.0, {}).get("auto"))
check("метрика target_stops_by_rule", metrics.get("target_stops_by_rule") >= 1,
      metrics.get("target_stops_by_rule"))
check("список снятых целей возвращён вызывающему", res["closed"] == [120.0], res)
targets.add_levels("TATN", [(117.0, targets.RED, 20260901, 20270901, "6-6")])
res2 = targets.apply_price_rules("TATN", 100.0, "long")
check("пробитый красный оставлен в файле (линия видна в QUIK)",
      117.0 in {p["level"] for p in levels_of("TATN")})
check("пробитый красный вернулся в breached — печать «СРОЧНО ПРОДАТЬ»",
      res2["breached"] == [117.0], res2)
check("без достигнутых зелёных стоп не плодится", res2["stops"] == [], res2)
res3 = targets.apply_price_rules("LKOH", 130.0, "long")
check("повторный вызов идемпотентен (117 уже есть)", res3["stops"] == [], res3)

print("\nОШИБОК:", len(FAILS), FAILS)
sys.exit(1 if FAILS else 0)
