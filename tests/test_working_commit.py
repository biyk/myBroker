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

shutil.rmtree(tmp, ignore_errors=True)
bad = sum(1 for _, ok in cases if not ok)
print(f"\nОШИБОК: {bad}  (кейсов: {len(cases)})")
sys.exit(1 if bad else 0)
