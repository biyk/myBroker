"""Офлайн-регресс парсера bond-ветки (extract_bonds). Сеть не трогаем: llm.text_chat
подменён и возвращает ГОТОВЫЙ сырой ответ модели. Проверяем ровно то, что сломалось
на боевом прогоне 13.10 и было починено 14.10:

  1. На LM Studio qwen3.6 никогда не отдаёт чистый content — text_chat возвращает
     reasoning_content, где модель ЭХО-ЦИТИРУЕТ строку формата из промпта. Парсер
     обязан ОТБРАСЫВАТЬ такие строки (плейсхолдеры '<'/'>'/'…'), иначе получаем
     фантомные бонды из самого промпта.
  2. Конкретного ПРИМЕРА с реальным тикером в промпте больше нет (model копировала
     его значения в чужие сообщения) — проверяем, что промпт его не содержит.
  3. True-позитивы (реальные «Облигация: …» строки, в т.ч. с markdown) извлекаются,
     «Облигация: нет» не порождает бонд, дубли схлопываются.
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)
sys.stdout.reconfigure(encoding="utf-8")

from lib import agent, config  # noqa: E402

# метрики/кэш не пишем в рабочие файлы
config.METRICS_FILE = "temp/policy_test/metrics_bond.json"
config.BONDS_BUDGET_SEC = 0  # бюджет не ограничиваем (network всё равно мок)

# _isin_from_name читает каталог MOEX — в офлайне глушим, пусть isin остаётся ""
agent._isin_from_name = lambda nm, bm: ""

fails = []


def run_extract(raw_reply, message_text="упомянуты ОФЗ и купон"):
    """Вызывает реальный extract_bonds с mock-ответом модели."""
    captured = {}

    def fake_text_chat(*a, **k):
        captured["prompt"] = a[0] if a else k.get("content", "")
        return raw_reply

    orig = agent.llm.text_chat
    agent.llm.text_chat = fake_text_chat
    try:
        bonds = agent.extract_bonds(message_text)
    finally:
        agent.llm.text_chat = orig
    return bonds, captured


def check(label, cond, extra=""):
    print(f"  {'✓' if cond else '✗'} {label}" + (f"  {extra}" if extra else ""))
    if not cond:
        fails.append(label)


# ─── 1. PROMPPT: нет конкретного примера-тикера (защита от копирования) ───
print("=== промпт ===")
check("BONDS_PROMPT не содержит пример «ОФЗ 26242»",
      "ОФЗ 26242" not in agent.BONDS_PROMPT)
check("BONDS_PROMPT требует маркер «Облигация:»", "Облигация:" in agent.BONDS_PROMPT)

# ─── 2. LM reasoning-dump: эхо шаблона + реальные бонды ───
print("\n=== reasoning-dump с эхом шаблона ===")
LM_DUMP = """Here's a thinking process:

1. **Analyze User Input:**
   - Format: each bond on a new line, strictly: `Облигация: <название> | ISIN: <RU000... или нет> | Купон: <значение или нет>`
   - If none: `Облигация: нет`

2. **Apply Format:**
   - Облигация: ОФЗ 26212 | ISIN: RU000A0JSAB0 | Купон: 9.6%
   - Облигация: ЛОК-облигация 8% | ISIN: нет | Купон: 8%
   - Check with "нет"."""
bonds, _ = run_extract(LM_DUMP)
names = [b["name"] for b in bonds]
check("эхо-шаблон '<название>' НЕ стал бондом",
      all("<" not in n and ">" not in n for n in names), str(names))
check("извлечены 2 реальных бонда", len(bonds) == 2, str(names))
check("ОФЗ 26212 схвачен с ISIN",
      any(b["name"] == "ОФЗ 26212" and b["isin"] == "RU000A0JSAB0" for b in bonds))

# ─── 3. «Облигация: нет» → 0 бондов ───
print("\n=== чистое «нет» ===")
bonds, _ = run_extract("Облигация: нет")
check("«Облигация: нет» не порождает бонд", len(bonds) == 0, str(bonds))

# ─── 4. только эхо шаблона (без реальных бондов) → 0 фантомов ───
print("\n=== только эхо шаблона (главная защита от фантомов) ===")
ECHO_ONLY = """Задача решается в формате:
Облигация: <название> | ISIN: <RU000... или нет> | Купон: <значение или нет>
Если облигаций в тексте нет — ответь ровно одной строкой: Облигация: нет"""
bonds, _ = run_extract(ECHO_ONLY)
check("никаких фантомных бондов из шаблона", len(bonds) == 0, str(bonds))

# ─── 5. markdown-обёртка на реальном бонде ───
print("\n=== markdown/жирный ===")
bonds, _ = run_extract("**Облигация:** ОФЗ 26224 | ISIN: нет | Купон: 14%")
check("markdown stripped, 1 бонд",
      len(bonds) == 1 and bonds[0]["name"] == "ОФЗ 26224"
      and "*" not in bonds[0]["name"], str(bonds))

# ─── 6. дедупликация повтора ───
print("\n=== дедупликация ===")
bonds, _ = run_extract(
    "Облигация: ОФЗ 26212 | ISIN: RU000A0JSAB0 | Купон: 9.6%\n"
    "Облигация: ОФЗ 26212 | ISIN: RU000A0JSAB0 | Купон: 9.6%")
check("дубль схлопнулся в один", len(bonds) == 1, str(bonds))

# ─── 7. хвост reasoning после «Купон: нет» не попадает в заметку ───
print("\n=== хвост размышления после Купон: нет ===")
bonds, _ = run_extract(
    "Or maybe just `Облигация: ОФЗ | ISIN: нет | Купон: нет` since ОФЗ-ПД is a type of ОФЗ.")
check("Купон: нет + prose → заметка пустая",
      len(bonds) == 1 and bonds[0]["name"] == "ОФЗ" and bonds[0]["coupon_note"] == "",
      str(bonds))

# ─── 8. приукрашенное «нет» (кавычки/галочка/хвост прозы) → 0 фантомов ───
# ЗАМЕР 14.10 (pipeline --dry-run msg 2907): модель в reasoning оформляет строку
# отрицания как «"нет"», «нет✅», «нет". I will just output…», «нет as instructed» —
# точное сравнение nm=='нет' их пропускало, и в портфель ехал фантом с именем «нет…».
print("\n=== приукрашенное отрицание (защита от фантомов-«нет») ===")
DECORATED_NO = """Let me verify. The text has no bonds, so I output:
Облигация: "нет"
Облигация: `нет`
Облигация: нет✅
Облигация: нет". I will just output exactly that.
Облигация: нет as instructed."""
bonds, _ = run_extract(DECORATED_NO)
check("ни одной приукрашенной строки «нет» не стало бондом",
      len(bonds) == 0, str(bonds))

# ─── 9. приукрашенное «нет» НЕ съедает настоящий бонд рядом ───
print("\n=== «нет»-декор рядом с реальным бондом ===")
bonds, _ = run_extract(
    "Облигация: нет✅\n"
    "Облигация: ОФЗ 26212 | ISIN: RU000A0JSAB0 | Купон: 9.6%")
check("фантом «нет✅» отброшен, реальный ОФЗ остался",
      len(bonds) == 1 and bonds[0]["name"] == "ОФЗ 26212", str(bonds))

print("\nОШИБОК:", len(fails))
sys.exit(1 if fails else 0)
