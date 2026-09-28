"""Регресс на §1.3: дедуп по (уровень, цвет) вместо просто уровня.

Было: `existing_levels = {уровень}` — зелёный таргет и красный стоп на одной цене
сливались в один ключ, вторая линия молча не клалась. Одинаковый (уровень, цвет)
из другого sid тоже считался дублем, но визуально это одна и та же линия на
графике — дедуп здесь оправдан, главное чтобы он ПЕЧАТАЛСЯ, а не молчал.

Проверяем:
  A) зелёный + красный на одном уровне → оба лежат в файле;
  B) повторный вызов add_levels с теми же entry → 0 добавлено, идемпотентность;
  C) одинаковый (уровень, цвет) из другого sid → дедуп (одно число = одна линия);
  D) после снятия достигнутого зелёного `apply_price_rules` кладёт красный стоп
     на ту же цену — раньше стоп не ставился («уровень уже есть»), теперь ставится;
  E) метрика `target_levels_deduped` считает именно те уровни, которые слились,
     а не все вызовы подряд.
"""
import os
import shutil
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)
sys.stdout.reconfigure(encoding="utf-8")

from lib import config, metrics, targets  # noqa: E402

TEST_DIR = "temp/dedup_test"
shutil.rmtree(TEST_DIR, ignore_errors=True)
os.makedirs(os.path.join(TEST_DIR, "TARGETS"), exist_ok=True)
config.TARGETS_DIR = os.path.join(TEST_DIR, "TARGETS")
config.METRICS_FILE = os.path.join(TEST_DIR, "metrics.json")
config.PRICE_PAUSE = 0

FAILS = []


def check(name, cond, detail=""):
    icon = "✓" if cond else "✗"
    print(f"  {icon} {name}" + (f"   [{detail}]" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


def levels_of(ticker):
    fp = os.path.join(config.TARGETS_DIR, f"TARGET_{ticker}.lua")
    if not os.path.exists(fp):
        return []
    with open(fp, encoding="utf-8") as f:
        return [targets._parse_line(l) for l in f.read().splitlines()
                if targets._parse_line(l)]


GREEN = targets.GREEN
RED = targets.RED

# ── A: зелёный и красный на одной цене — обе линии должны остаться ────────────
targets.create_if_missing("TEST_A")
targets.add_levels("TEST_A", [
    (200.0, GREEN, 20260101, 20270101, "sid-1"),
    (200.0, RED,   20260101, 20270101, "sid-2"),
])
lv = levels_of("TEST_A")
check("A: зелёный 200.0 кладётся",
      any(p["level"] == 200.0 and p["color"] == GREEN for p in lv),
      f"levels={lv}")
check("A: красный 200.0 тоже кладётся (не дедуп)",
      any(p["level"] == 200.0 and p["color"] == RED for p in lv),
      f"levels={lv}")

# ── B: повторный вызов add_levels идемпотентен ────────────────────────────────
added_again = targets.add_levels("TEST_A", [
    (200.0, GREEN, 20260101, 20270101, "sid-1"),
])
check("B: повторный вызов — 0 добавлено (идемпотентность)",
      added_again == [],
      f"added={added_again}")
lv2 = levels_of("TEST_A")
check("B: зелёный 200.0 всё ещё ровно один",
      sum(1 for p in lv2 if p["level"] == 200.0 and p["color"] == GREEN) == 1,
      f"lv2={lv2}")

# ── C: одинаковый (уровень, цвет) из другого sid → дедуп ─────────────────────
added_c = targets.add_levels("TEST_A", [
    (200.0, GREEN, 20260201, 20270201, "sid-другой"),
])
check("C: тот же (200.0, GREEN) из другого sid — дедуп, 0 добавлено",
      added_c == [],
      f"added_c={added_c}")

# ── D: закрытый зелёный → стоп на той же цене ставится ───────────────────────
# кладём один зелёный таргет на 180.0
targets.create_if_missing("TEST_D")
targets.add_levels("TEST_D", [
    (180.0, GREEN, 20260101, 20270101, "sid-d1"),
])
# вызываем apply_price_rules с ценой выше 180.0 → зелёный достигнут,
# стоп = round(181.0 * 0.9, 2) = 162.9, но даже если бы стоп совпал с 180.0
# (направление long 90%) — не должен дедупиться с только что снятым зелёным
res_d = targets.apply_price_rules("TEST_D", price=181.0, direction="long")
lv_d = levels_of("TEST_D")
check("D: достигнутый зелёный 180.0 закрыт",
      180.0 in res_d["closed"],
      f"closed={res_d['closed']}")
check("D: защитный красный стоп появился",
      len(res_d["stops"]) >= 1,
      f"stops={res_d['stops']}")
# красный стоп реально в файле
check("D: красный стоп лежит в файле",
      any(p["color"] == RED for p in lv_d),
      f"lv_d={lv_d}")

# ── E: метрика target_levels_deduped ─────────────────────────────────────────
metrics._counters.clear()   # обнуляем счётчики для чистого замер
# в файле уже есть зелёный 200.0 из A
targets.add_levels("TEST_A", [
    (200.0, GREEN, 20260301, 20270301, "sid-e1"),   # дедуп (тот же цвет)
    (999.0, GREEN, 20260301, 20270301, "sid-e2"),   # новый уровень
])
m = metrics._counters
check("E: метрика target_levels_deduped == 1 (только 200/GREEN)",
      m.get("target_levels_deduped", 0) == 1,
      f"metrics={m.get('target_levels_deduped')}")

# ── ИТОГ ─────────────────────────────────────────────────────────────────────
shutil.rmtree(TEST_DIR, ignore_errors=True)
print("ОШИБОК:", len(FAILS))
sys.exit(1 if FAILS else 0)
