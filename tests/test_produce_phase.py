"""Регресс Фаза 2: параллельный производитель + слияние по варианту B.

Офлайн: агент/судья/разбор вложений подменены, сети нет (no_fetch=True), working.json —
в отдельном temp-каталоге. Проверяем, что комплементарные уровни из ТЕКСТового и
ATTACH-проходов сливаются в одну запись (текст дал таргет, фото дало стоп).

Запуск: python tests/test_produce_phase.py
"""
import io
import os
import shutil
import sys
import tempfile

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

from lib import agent, attachments, config, metrics, stages, working  # noqa: E402

# Регресс параллельного производителя + слияния варианта B идёт по СТАРОМУ JSON-пути
# (подменён agent.extract_signals). Laya/race ветку глушим: у неё свой тест.
config.LAYA_ENABLED = False

tmp = tempfile.mkdtemp(prefix="produce_test_")
config.WORKING_FILE = os.path.join(tmp, "working.json")
config.LOCK_FILE = os.path.join(tmp, "working.json.lock")
config.METRICS_FILE = os.path.join(tmp, "metrics.json")
metrics._counters.clear()

FAILS = []


def check(name, cond, detail=""):
    icon = "✓" if cond else "✗"
    extra = f"   [{detail}]" if detail and not cond else ""
    print(f"  {icon} {name}{extra}")
    if not cond:
        FAILS.append(name)


# ── подмены: никакого LM/Omni/сети ───────────────────────────────────────────
def fake_extract(msg_id, message_text, attachment_text=""):
    """Текстовый проход даёт таргет; проход по вложению — стоп. Ключ записи одинаков.
    Только для msg_id=1001; остальные — пустое извлечение (проверка гейта/коммита)."""
    if msg_id != 1001:
        return {"signals": [], "bonds": []}
    if attachment_text:   # attach-pass
        return {"signals": [{"name": "Газпром", "ticker": "GAZP",
                             "target": None, "target_pct": None, "direction": "long",
                             "stop": 100.0, "horizon": None, "dividend": None,
                             "quote": "фото: стоп 100"}],
                "bonds": []}
    # text-pass
    return {"signals": [{"name": "Газпром", "ticker": "GAZP",
                         "target": 120.0, "target_pct": None, "direction": "long",
                         "stop": None, "horizon": None, "dividend": None,
                         "quote": "текст: таргет 120"}],
            "bonds": []}


agent.extract_signals = fake_extract
agent.judge_extraction = lambda text, att, ext: (True, ext, [])
attachments.parse_attachment = lambda path, caption="": "РАСПОЗНАНО: Газпром, стоп 100"
attachments.cached_kind = lambda path: "vision"

# dummy путь вложения: файл не читается (parse подменён), важно что это НЕ кортеж
att_path = os.path.join(tmp, "photo.jpg")
with open(att_path, "w") as f:
    f.write("x")

messages = [
    {"id": 1001, "date": "2026-09-20", "source": "export",
     "text": "Газпром таргет 120", "attachments": [att_path]},
    {"id": 1002, "date": "2026-09-20", "source": "export",
     "text": "просто текст без тикеров", "attachments": []},
    {"id": 1003, "date": "2026-09-20", "source": "export",
     "text": "", "attachments": []},   # пустое — skip
]

print("=== run_produce_phase (no_fetch=True) ===")
stages.run_produce_phase(messages, no_fetch=True)

data = working.load()
sigs = {s["msg_id"]: s for s in data["signals"]}

check("сообщение 1002 помечено обработанным (пустое извлечение)", working.is_processed(1002))
check("полностью пустое 1003 (ни текста, ни вложений) НЕ порождает задач", not working.is_processed(1003))
check("GAZP — ровно одна запись (слияние, не дубль)",
      len([s for s in data["signals"] if s.get("ticker") == "GAZP"]) == 1,
      str(data["signals"]))

gaz = next((s for s in data["signals"] if s.get("ticker") == "GAZP"), {})
check("слияние вариант B: таргет из ТЕКСТА = 120", gaz.get("target") == 120.0, str(gaz))
check("слияние вариант B: стоп из ФОТО = 100", gaz.get("stop") == 100.0, str(gaz))
check("запись verified", gaz.get("verified") is True, str(gaz))
check("запись pending (до финала)", gaz.get("status") == "pending", str(gaz))

# повторный прогон того же сообщения не плодит дублей (идемпотентность коммита)
before = len(working.load()["signals"])
stages.run_produce_phase(messages, no_fetch=True)
check("повторный прогон не удваивает записи", len(working.load()["signals"]) == before,
      f"{before} -> {len(working.load()['signals'])}")

shutil.rmtree(tmp, ignore_errors=True)
print("\nОШИБОК:", len(FAILS))
sys.exit(1 if FAILS else 0)
