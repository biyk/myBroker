"""Регресс на «пустые сообщения переанализируются каждый запуск».

Работает на копии working.json в отдельном временном каталоге — боевое состояние не трогает.
Запуск: python temp/test_working_commit.py
"""
import io
import json
import os
import shutil
import sys
import tempfile

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from lib import config, working  # noqa: E402

tmp = tempfile.mkdtemp(prefix="working_test_")
config.WORKING_FILE = os.path.join(tmp, "working.json")
config.LOCK_FILE = os.path.join(tmp, "working.json.lock")

# фиксированный run_id для первых кейсов (старый run), чтобы они не зависели от pid
working.set_run_id("run-initial")

with open(config.WORKING_FILE, "w", encoding="utf-8") as f:
    json.dump({"meta": {"updated": ""}, "signals": [], "bonds": [],
               "processed_msg_ids": [111]}, f)

cases = []


def check(title, cond):
    cases.append((title, cond))
    print(f"  {'✓' if cond else '✗'} {title}")


# 1) сообщение с сигналом
nsig, nbond = working.commit(222, "2026-09-28", {"signals": [{"name": "Интер РАО", "ticker": "IRAO"}],
                                                 "bonds": []}, "export")
check("сигнал закоммичен", nsig == 1 and len(working.load()["signals"]) == 1)
check("msg_id с сигналом помечен обработанным", working.is_processed(222))

# 2) пустое сообщение (ни сигналов, ни облигаций) — раньше молча оставалось необработанным
nsig, nbond = working.commit(333, "2026-09-28", {"signals": [], "bonds": []}, "export")
check("пустое сообщение вернуло 0/0", (nsig, nbond) == (0, 0))
check("пустое msg_id ТОЖЕ помечен обработанным", working.is_processed(333))

# 3) сообщение только с облигацией
working.commit(444, "2026-09-28", {"signals": [], "bonds": [{"name": "ГОЭ", "isin": "RU000A"}]}, "export")
check("msg_id с облигацией помечен обработанным", working.is_processed(444))

# 4) повторный commit того же msg_id не дублирует запись в processed_msg_ids
working.commit(333, "2026-09-28", {"signals": [], "bonds": []}, "export")
ids = working.load()["processed_msg_ids"]
check("processed_msg_ids без дублей", ids.count(333) == 1)

# 5) старый msg_id не потерян
check("ранее обработанный msg_id сохранился", working.is_processed(111))

# 6) дедуп сигналов по (msg_id, ticker, name)
before = len(working.load()["signals"])
working.commit(222, "2026-09-28", {"signals": [{"name": "Интер РАО", "ticker": "IRAO"}], "bonds": []}, "export")
check("повторный тот же сигнал не удваивается", len(working.load()["signals"]) == before)

# 7) 🔴 merge `verified` ВНУТРИ одного прогона (text/attach — две ноги):
# консервативно И, даже если первый вызов был verified=False.
working.set_run_id("run-A")
working.commit(555, "2026-09-28",
               {"signals": [{"name": "ХХ", "ticker": "XX", "target": 1.0}], "bonds": []},
               "export", verified=False)
s = [x for x in working.load()["signals"] if x["msg_id"] == 555][0]
check("кейс7a: первый проход verified=False записался как False", s["verified"] is False)
working.commit(555, "2026-09-28",
               {"signals": [{"name": "ХХ", "ticker": "XX", "target": 1.0}], "bonds": []},
               "export", verified=True)
s = [x for x in working.load()["signals"] if x["msg_id"] == 555][0]
check("кейс7b: та же нога другого типа в том же run_id НЕ поднимает True (sticky False в силе)",
      s["verified"] is False)

# 8) 🔴 merge `verified` МЕЖДУ прогонами (разный run_id): last-writer-wins —
# свежий судья перетирает залипший false (случай FEES msg 2916 после починки роутера).
working.set_run_id("run-B")
working.commit(555, "2026-09-28",
               {"signals": [{"name": "ХХ", "ticker": "XX", "target": 1.0}], "bonds": []},
               "export", verified=True)
s = [x for x in working.load()["signals"] if x["msg_id"] == 555][0]
check("кейс8: новый run_id + verified=True поднимает флаг (починка FEES)",
      s["verified"] is True and s.get("run_id") == "run-B")

# 9) обратный случай: свежий прогон может и понизить — last-writer-wins симметричен
working.set_run_id("run-C")
working.commit(555, "2026-09-28",
               {"signals": [{"name": "ХХ", "ticker": "XX", "target": 1.0}], "bonds": []},
               "export", verified=False)
s = [x for x in working.load()["signals"] if x["msg_id"] == 555][0]
check("кейс9: новый run_id + verified=False понижает флаг", s["verified"] is False)

# 10) bonds: та же политика run_id работает и для облигаций
working.set_run_id("run-D")
working.commit(666, "2026-09-28",
               {"signals": [], "bonds": [{"name": "ОБ", "isin": "RU000X"}]},
               "export", verified=False)
b = [x for x in working.load()["bonds"] if x["msg_id"] == 666][0]
check("кейс10a: bond verified=False записан", b["verified"] is False)
working.set_run_id("run-E")
working.commit(666, "2026-09-28",
               {"signals": [], "bonds": [{"name": "ОБ", "isin": "RU000X"}]},
               "export", verified=True)
b = [x for x in working.load()["bonds"] if x["msg_id"] == 666][0]
check("кейс10b: bond verified поднимается новым прогоном", b["verified"] is True)

# 11) 🔴 Срез по входу прогона (`prune_to`): всё, чей msg_id вне текущего входа,
# уезжает в working.archive.json; текущий вход остаётся.
working.set_run_id("run-PRUNE")
# сейчас в базе msg_id: 222, 333, 444, 555, 666 — срезаем до {222, 444}
info = working.prune_to([222, 444])
d = working.load()
check("кейс11a: после среза остались только signals текущих msg_id",
      {s["msg_id"] for s in d["signals"]} == {222})
check("кейс11b: после среза остались только bonds текущих msg_id",
      {b["msg_id"] for b in d["bonds"]} <= {222, 444})
check("кейс11c: processed_msg_ids срезан до входа",
      set(d["processed_msg_ids"]) <= {222, 444})
check("кейс11d: счётчики среза показывают сколько уехало в архив",
      info["sig_arch"] > 0 and info["bond_arch"] >= 0)
arch_p = info["archive_path"]
check("кейс11e: working.archive.json создан рядом с working.json",
      os.path.exists(arch_p))
with open(arch_p, encoding="utf-8") as f:
    arch = json.load(f)
check("кейс11f: архив содержит вытесненные сигналы",
      any(s["msg_id"] in (555,) for s in arch["signals"]))
# 12) повторный срез с тем же входом ничего не добавляет в архив (дедуп по ключам)
before_arch = len(arch["signals"])
info2 = working.prune_to([222, 444])
with open(arch_p, encoding="utf-8") as f:
    arch2 = json.load(f)
check("кейс12: повторный срез не удваивает архив",
      len(arch2["signals"]) == before_arch)

shutil.rmtree(tmp, ignore_errors=True)
bad = sum(1 for _, ok in cases if not ok)
print(f"\nОШИБОК: {bad}  (кейсов: {len(cases)})")
sys.exit(1 if bad else 0)
