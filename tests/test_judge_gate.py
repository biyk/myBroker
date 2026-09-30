"""Гейт судьи (решение 2026-09-28): судья стоит ~95 с против ~3 с у агента, поэтому он
не вызывается, если агент не нашёл ни сигналов, ни облигаций. Проверка офлайн: и агент,
и судья подменены, сеть и working.json не трогаем."""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)
sys.stdout.reconfigure(encoding="utf-8")

from lib import agent, config, metrics, stages, working  # noqa: E402

# Тест проверяет старый JSON-путь (агент extract_signals → судья). Laya/race ветку
# глушим: у неё свой офлайн-регресс tests/test_laya_decide.py.
config.LAYA_ENABLED = False

config.WORKING_FILE = "temp/policy_test/working_judge.json"
config.LOCK_FILE = "temp/policy_test/working_judge.lock"
config.METRICS_FILE = "temp/policy_test/metrics_judge.json"

calls = []
working.commit = lambda *a, **k: (0, 0)          # ничего не пишем на диск
agent.judge_extraction = lambda text, att, ext: (
    calls.append(ext), (True, ext, []))[1]

MSG = {"id": 1, "date": "2026-09-20", "source": "export", "attachments": [],
       "text": "просто сообщение без тикеров"}

print("=== пустое извлечение: судья не нужен ===")
agent.extract_signals = lambda mid, text, att: {"signals": [], "bonds": []}
before = metrics.get("judge_skipped_empty")
res = stages._process_message(1, 1, MSG)
check_empty = not calls and metrics.get("judge_skipped_empty") == before + 1
print(f"  {'✓' if check_empty else '✗'} судья не вызван, judge_skipped_empty +1 "
      f"(результат: {res})")

print("\n=== непустое извлечение: судья обязателен ===")
agent.extract_signals = lambda mid, text, att: {
    "signals": [{"name": "Газпром", "ticker": "GAZP", "target": 120}], "bonds": []}
calls.clear()
res = stages._process_message(1, 1, MSG)
check_full = len(calls) == 1 and calls[0]["signals"]
print(f"  {'✓' if check_full else '✗'} судья вызван один раз (результат: {res})")

print("\n=== облигация без сигналов тоже уходит к судье ===")
agent.extract_signals = lambda mid, text, att: {
    "signals": [], "bonds": [{"name": "ОФЗ 26212", "coupon_note": "купон 12"}]}
calls.clear()
stages._process_message(1, 1, MSG)
check_bond = len(calls) == 1
print(f"  {'✓' if check_bond else '✗'} bonds без signals — не пустое извлечение")

fails = [c for c in (check_empty, check_full, check_bond) if not c]
print("\nОШИБОК:", len(fails))
sys.exit(1 if fails else 0)
