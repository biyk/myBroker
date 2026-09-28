"""§3.1 регресс: индикатор риска судьи judge_corrections_applied / judge_calls.

Проверяем офлайн: llm.text_chat подменён, боевой кэш/сеть/working не трогаем
(config.AGENT_RAW_DIR и METRICS_FILE уведены в temp/policy_test). Сценарии:
  A  живой судья перетёр агента            -> judge_calls +1, judge_corrections_applied +1
  B  живой судья согласен (без corrected)  -> judge_calls +1, corrections +0
  C  повтор тех же входов = попадание в кэш   -> judge_calls НЕ растёт, judge_cache_hits +1
  D  metrics.judge_risk() считает дробь и None при нуле вызовов
  E  print_summary печатает строку индикатора с вердиктом по порогу
"""
import io
import json
import os
import shutil
import sys

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

from lib import agent, config, llm, metrics  # noqa: E402

POLICY = "temp/policy_test"
os.makedirs(POLICY, exist_ok=True)
config.AGENT_RAW_DIR = os.path.join(POLICY, "agent_raw_judge_risk")
shutil.rmtree(config.AGENT_RAW_DIR, ignore_errors=True)
os.makedirs(config.AGENT_RAW_DIR, exist_ok=True)
config.METRICS_FILE = os.path.join(POLICY, "metrics_judge_risk.json")
if os.path.exists(config.METRICS_FILE):
    os.remove(config.METRICS_FILE)

fails = []


def check(name, cond):
    print(f"  {'✓' if cond else '✗'} {name}")
    if not cond:
        fails.append(name)


def run_judge(message_text, extraction, response_obj):
    """Один живой вызов judge_extraction с подменённым llm.text_chat."""
    raw = json.dumps(response_obj, ensure_ascii=False)
    agent.llm.text_chat = lambda *a, **k: raw
    return agent.judge_extraction(message_text, "", extraction)


AGENT_OUT = {"signals": [{"name": "Газпром", "ticker": "GAZP", "target": 100.0,
                          "target_pct": None, "direction": "long", "stop": None,
                          "horizon": "12 месяцев", "dividend": None, "quote": "x"}],
             "bonds": []}

print("=== A: судья перетёр агента ===")
metrics._counters.clear()
corrected = json.loads(json.dumps(AGENT_OUT))
corrected["signals"][0]["target"] = 120.0
verified, final, _ = run_judge(
    "сообщение A", AGENT_OUT,
    {"verified": False, "problems": ["таргет неверный"], "corrected": corrected})
check("A: judge_calls == 1", metrics.get("judge_calls") == 1)
check("A: judge_corrections_applied == 1", metrics.get("judge_corrections_applied") == 1)
check("A: итог = corrected судьи (120)", final["signals"][0]["target"] == 120.0)

print("\n=== B: судья согласен, правки нет ===")
metrics._counters.clear()
run_judge("сообщение B", AGENT_OUT, {"verified": True, "problems": [], "corrected": {}})
check("B: judge_calls == 1", metrics.get("judge_calls") == 1)
check("B: judge_corrections_applied == 0", metrics.get("judge_corrections_applied") == 0)

print("\n=== C: повтор = попадание в кэш, знаменатель не растёт ===")
# те же входы, что в A: вердикт уже лежит в кэше
metrics._counters.clear()
agent.llm.text_chat = lambda *a, **k: (_ for _ in ()).throw(
    AssertionError("на кэш-хите llm.text_chat звать нельзя"))
run_judge("сообщение A", AGENT_OUT, {})   # ответ не будет использован — сработает кэш
check("C: judge_calls == 0 (кэш не плодит повтор)", metrics.get("judge_calls") == 0)
check("C: judge_cache_hits == 1", metrics.get("judge_cache_hits") == 1)

print("\n=== D: metrics.judge_risk() ===")
jr = metrics.judge_risk({"judge_calls": 10, "judge_corrections_applied": 3})
check("D: дробь 3/10 == 0.3", jr is not None and abs(jr[2] - 0.3) < 1e-9)
check("D: при нуле вызовов -> None", metrics.judge_risk({"judge_calls": 0}) is None)

print("\n=== E: print_summary печатает индикатор и вердикт ===")
metrics._counters.clear()
metrics.inc("judge_calls", 10)
metrics.inc("judge_corrections_applied", 5)   # 50% — выше дефолтного порога 10%
buf = io.StringIO()
_real_stdout, sys.stdout = sys.stdout, buf
try:
    metrics.print_summary()
finally:
    sys.stdout = _real_stdout
out = buf.getvalue()
check("E: есть строка «индикатор судьи»", "индикатор судьи" in out)
check("E: доля 5/10 показана", "5/10 = 50%" in out)
check("E: вердикт «ПОРА МЕНЯТЬ МОДЕЛЬ»", "ПОРА МЕНЯТЬ МОДЕЛЬ" in out)

print("\nОШИБОК:", len(fails))
sys.exit(1 if fails else 0)
