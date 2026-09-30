# -*- coding: utf-8 -*-
"""Калибровка парсера текстовой извлекающей ветки (план §4).

Меряем ТОЧНОСТЬ ПАРСЕРА (детерминированную часть laya/race-пути) — это то, что
прогоняется без сети и моделей. Золотая разметка: для каждого типового ответа модели
в формате гонки (Бумага/Цена/Потенциал/Горизонт/Обоснование) ожидаем либо сигнал
{name,ticker,target,target_pct,horizon,direction}, либо класс defer/none/nofmt.

Категории выборки (репрезентативны по бенчу 30.09):
  • single-simple  — одна бумага, только название/цена;
  • single-pct     — одна бумага с % / апсайд / «Цель» / запятой-десятичной;
  • short          — направление «шорт» в обосновании;
  • bonds-only     — «Бумага: нет» (акций нет) → 0 сигналов, НЕ defer;
  • multi          — «Бумага: несколько» / два блока → defer;
  • nofmt          — мусор без ключей → None (падение на старый JSON-путь).

Порог: суммарная точность по полям ≥ 90%, иначе exit 1.
Логи: temp/calibrate_log.txt, temp/calibrate_results.json.

Живой режим (опция): --live гоняет extract_one() по реальным серверам (LM Studio /
OmniRouter) — требует поднятых моделей; по умолчанию выключен, чтобы тест оставался
офлайн-детерминированным.

Запуск: python tests/test_extract_calibrate.py
"""
import io
import json
import os
import sys

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

from lib import agent, config  # noqa: E402

# ------------------------------------------------------------------ корпус
# Каждый кейс: msg — исходное сообщение (для --live), ans — эталонный ответ модели
# в формате гонки, exp — ожидание.
#   exp.kind: 'signal' | 'defer' | 'none' | 'nofmt'
#   для signal поля: name (обяз.), target, target_pct, horizon, direction, ticker (опц.)
#   отсутствие поля в exp = не проверяем его.
def _sig(name, **kw):
    e = {"kind": "signal", "name": name}
    e.update(kw)
    return e


CASES = [
    # ---- single-simple ----
    {"id": "s01", "cat": "single-simple",
     "msg": "Сбербанк сейчас интересно, целись в 300",
     "ans": "Бумага: Сбербанк\nЦена: 300\nПотенциал роста: нет\nГоризонт: не указано\nОбоснование: недорого",
     "exp": _sig("Сбербанк", target=300.0, target_pct=None, horizon=None, direction="long")},
    {"id": "s02", "cat": "single-simple",
     "msg": "Смотрю на SBER",
     "ans": "Бумага: SBER\nЦена: 300\nПотенциал роста: нет\nГоризонт: нет\nОбоснование: техника",
     "exp": _sig("SBER", ticker="SBER", target=300.0, target_pct=None, horizon=None, direction="long")},
    {"id": "s03", "cat": "single-simple",
     "msg": "МТС телеком",
     "ans": "Бумага: МТС\nЦена: 240\nПотенциал роста: нет\nГоризонт: не указано\nОбоснование: недооценён",
     "exp": _sig("МТС", target=240.0, target_pct=None, horizon=None, direction="long")},
    {"id": "s04", "cat": "single-simple",
     "msg": "Магнит",
     "ans": "Бумага: Магнит\nЦена: 5200\nПотенциал роста: 8\nГоризонт: полгода\nОбоснование: ритейл",
     "exp": _sig("Магнит", target=5200.0, target_pct=8.0, horizon="полгода", direction="long")},
    {"id": "s05", "cat": "single-simple",
     "msg": "ПИК стройка",
     "ans": "Бумага: ПИК\nЦена: 800\nПотенциал роста: 22\nГоризонт: 3 месяца\nОбоснование: портфель заказов",
     "exp": _sig("ПИК", target=800.0, target_pct=22.0, horizon="3 месяца", direction="long")},

    # ---- single-pct / апсайд / вариации ключей и чисел ----
    {"id": "p01", "cat": "single-pct",
     "msg": "Газпром растёт, таргет 130",
     "ans": "Бумага: Газпром\nЦена: 130\nПотенциал роста: 12\nГоризонт: полгода\nОбоснование: недооценён",
     "exp": _sig("Газпром", target=130.0, target_pct=12.0, horizon="полгода", direction="long")},
    {"id": "p02", "cat": "single-pct",
     "msg": "Лукойл с тысячеразрядной ценой",
     "ans": "Бумага: Лукойл\nЦена: 8 500 ₽\nПотенциал роста: ≈12%\nГоризонт: 1 месяц\nОбоснование: дивиденды",
     "exp": _sig("Лукойл", target=8500.0, target_pct=12.0, horizon="1 месяц", direction="long")},
    {"id": "p03", "cat": "single-pct",
     "msg": "Норникель, апсайд запятой",
     "ans": "Бумага: Норникель\nЦена: 15 800\nПотенциал роста: 15,5\nГоризонт: год\nОбоснование: металл",
     "exp": _sig("Норникель", target=15800.0, target_pct=15.5, horizon="год", direction="long")},
    {"id": "p04", "cat": "single-pct",
     "msg": "Татнефть, цель и срок другими словами",
     "ans": "Бумага: Татнефть\nЦель: 650\nПотенциал: 10\nСрок: 3 месяца\nКомментарий: выкуп",
     "exp": _sig("Татнефть", target=650.0, target_pct=10.0, horizon="3 месяца", direction="long")},
    {"id": "p05", "cat": "single-pct",
     "msg": "Ростелеком +20%",
     "ans": "Бумага: Ростелеком\nЦена: 70\nПотенциал роста: 20%\nГоризонт: полгода\nОбоснование: связь",
     "exp": _sig("Ростелеком", target=70.0, target_pct=20.0, horizon="полгода", direction="long")},
    {"id": "p06", "cat": "single-pct",
     "msg": "ФосАгро доходность",
     "ans": "Бумага: ФосАгро\nЦена: 7000\nДоходность %: 9\nГоризонт: год\nОбоснование: удобрения",
     "exp": _sig("ФосАгро", target=7000.0, target_pct=9.0, horizon="год", direction="long")},
    {"id": "p07", "cat": "single-pct",
     "msg": "Полюс, апсайд-ключ",
     "ans": "Бумага: Полюс\nЦена: 110\nАпсайд: 14\nГоризонт: 6 месяцев\nОбоснование: золото",
     "exp": _sig("Полюс", target=110.0, target_pct=14.0, horizon="6 месяцев", direction="long")},
    {"id": "p08", "cat": "single-pct",
     "msg": "X5",
     "ans": "Бумага: X5\nЦена: 2400\nПотенциал роста: 18\nГоризонт: 1 месяц\nОбоснование: ритейл",
     "exp": _sig("X5", ticker="X5", target=2400.0, target_pct=18.0, horizon="1 месяц", direction="long")},
    {"id": "p09", "cat": "single-pct",
     "msg": "Озон",
     "ans": "Бумага: Озон\nЦена: 3800\nПотенциал роста: 25\nГоризонт: 3 месяца\nОбоснование: маркетплейс",
     "exp": _sig("Озон", target=3800.0, target_pct=25.0, horizon="3 месяца", direction="long")},
    {"id": "p10", "cat": "single-pct",
     "msg": "Пустой горизонт — должен стать None, а не пустой строкой",
     "ans": "Бумага: Аэрофлот\nЦена: 60\nПотенциал роста: 10\nГоризонт: \nОбоснование: ",
     "exp": _sig("Аэрофлот", target=60.0, target_pct=10.0, horizon=None, direction="long")},
    {"id": "p11", "cat": "single-pct",
     "msg": "Северсталь без % ",
     "ans": "Бумага: Северсталь\nЦена: 400\nПотенциал роста: \nГоризонт: год\nОбоснование: металл",
     "exp": _sig("Северсталь", target=400.0, target_pct=None, horizon="год", direction="long")},

    # ---- short ----
    {"id": "d01", "cat": "short",
     "msg": "шорт по Северстали",
     "ans": "Бумага: Северсталь\nЦена: 400\nПотенциал роста: нет\nГоризонт: не указано\nОбоснование: ШОРТ, металл дорожает",
     "exp": _sig("Северсталь", target=400.0, target_pct=None, horizon=None, direction="short")},
    {"id": "d02", "cat": "short",
     "msg": "шортую ВТБ",
     "ans": "Бумага: ВТБ\nЦена: нет\nПотенциал роста: нет\nГоризонт: нет\nОбоснование: шортую после отчёта",
     "exp": _sig("ВТБ", target=None, target_pct=None, horizon=None, direction="short")},
    {"id": "d03", "cat": "short",
     "msg": "НМТП лонг",
     "ans": "Бумага: НМТП\nЦена: 4\nПотенциал роста: 30\nГоризонт: полгода\nОбоснование: порт",
     "exp": _sig("НМТП", target=4.0, target_pct=30.0, horizon="полгода", direction="long")},

    # ---- bonds-only → none (0 сигналов, НЕ defer) ----
    {"id": "b01", "cat": "bonds-only",
     "msg": "только ОФЗ 26238, купон 9%",
     "ans": "Бумага: нет\nЦена: нет\nПотенциал роста: нет\nГоризонт: нет\nОбоснование: только ОФЗ, купон 9%",
     "exp": {"kind": "none"}},
    {"id": "b02", "cat": "bonds-only",
     "msg": "облигация Газпромбанк, доходность 12",
     "ans": "Бумага: нет\nЦена: нет\nПотенциал роста: нет\nГоризонт: нет\nОбоснование: облигация Газпромбанк, доходность 12%",
     "exp": {"kind": "none"}},

    # ---- multi → defer ----
    {"id": "m01", "cat": "multi",
     "msg": "тут сбер и газпром и лукойл",
     "ans": "Бумага: несколько\nЦена: нет\nПотенциал роста: нет\nГоризонт: нет\nОбоснование: несколько эмитентов",
     "exp": {"kind": "defer"}},
    {"id": "m02", "cat": "multi",
     "msg": "сбер и лукойл оба интересны",
     "ans": "Бумага: Сбербанк\nЦена: 300\nПотенциал роста: 15\nГоризонт: 3 месяца\nОбоснование: отчёт\n"
            "Бумага: Лукойл\nЦена: 8500\nПотенциал роста: 12\nГоризонт: год\nОбоснование: дивиденды",
     "exp": {"kind": "defer"}},

    # ---- nofmt (мусор) → None ----
    {"id": "n01", "cat": "nofmt",
     "msg": "привет",
     "ans": "просто привет, ничего по формату",
     "exp": {"kind": "nofmt"}},
    {"id": "n02", "cat": "nofmt",
     "msg": "не понял",
     "ans": "Извините, я не могу помочь с этим.",
     "exp": {"kind": "nofmt"}},
]

# ------------------------------------------------------------------ сверка
FIELDS = ("name", "target", "target_pct", "horizon", "direction")


def _norm_name(s):
    return (s or "").strip().lower()


def _norm_hz(s):
    return None if s is None else str(s).strip().lower()


def _num_eq(a, b):
    if a is None or b is None:
        return a is None and b is None
    return abs(float(a) - float(b)) < 1e-6


def parsed_kind(parsed):
    if parsed is None:
        return "nofmt"
    if parsed.get("multi"):
        return "defer"
    if parsed.get("signals"):
        return "signal"
    return "none"


def grade(case, parsed):
    """Возвращает (kind_ok, {field: ok}, detail)."""
    exp = case["exp"]
    got_kind = parsed_kind(parsed)
    kind_ok = got_kind == exp["kind"]
    fields = {}
    detail = {"got_kind": got_kind}
    if exp["kind"] == "signal" and got_kind == "signal":
        sig = parsed["signals"][0]
        detail["sig"] = sig
        for f in FIELDS:
            if f not in exp:
                continue
            if f == "name":
                ok = _norm_name(sig.get("name")) == _norm_name(exp["name"])
            elif f == "horizon":
                ok = _norm_hz(sig.get("horizon")) == _norm_hz(exp.get("horizon"))
            elif f == "direction":
                ok = sig.get("direction") == exp.get("direction")
            else:  # target / target_pct
                ok = _num_eq(sig.get(f), exp.get(f))
            fields[f] = ok
        if "ticker" in exp:
            fields["ticker"] = (sig.get("ticker") or "").upper() == exp["ticker"].upper()
    return kind_ok, fields, detail


def main():
    live = "--live" in sys.argv
    log_lines = []

    def out(line=""):
        print(line, flush=True)
        log_lines.append(line)

    out("Калибровка парсера laya/race — %d кейсов" % len(CASES))
    if live:
        out("РЕЖИМ: --live (реальные модели; ans-эталон не используется)")
    else:
        out("РЕЖИМ: офлайн (парсер по эталонным ответам модели)")
    out("=" * 70)

    kind_stats = {"correct": 0, "total": 0}
    field_stats = {}   # field -> [correct, total]
    results = []

    for case in CASES:
        if live:
            ex, backend = agent.extract_one(case["msg"])
            parsed = ex  # extract_one уже возвращает распарсенный dict|None
        else:
            parsed = agent.parse_race_answer(case["ans"])
        kind_ok, fields, detail = grade(case, parsed)
        kind_stats["total"] += 1
        kind_stats["correct"] += int(kind_ok)
        for f, ok in fields.items():
            st = field_stats.setdefault(f, [0, 0])
            st[1] += 1
            st[0] += int(ok)
        bad = [f for f, ok in fields.items() if not ok]
        rec = {"id": case["id"], "cat": case["cat"], "kind_ok": kind_ok,
               "got_kind": detail["got_kind"], "field_fail": bad}
        results.append(rec)
        mark = "✓" if kind_ok and not bad else "✗"
        note = ""
        if not kind_ok:
            note = f".kind {case['exp']['kind']}→{detail['got_kind']}"
        elif bad:
            note = ".поля: " + ", ".join(f"{f}={detail['sig'].get(f)}" for f in bad)
        out(f"  {mark} {case['id']} [{case['cat']}] x{case['exp']['kind']}{note}")

    out("=" * 70)
    total_fields = sum(v[1] for v in field_stats.values())
    ok_fields = sum(v[0] for v in field_stats.values())
    out("Точность по типам (defer/none/signal/nofmt): "
        f"{kind_stats['correct']}/{kind_stats['total']}")
    for f in FIELDS + ("ticker",):
        if f in field_stats:
            c, t = field_stats[f]
            out(f"  поле {f:<11}: {c}/{t} = {100.0*c/t:.0f}%")
    checked = total_fields + kind_stats["total"]
    correct = ok_fields + kind_stats["correct"]
    overall = (100.0 * correct / checked) if checked else 0.0
    out(f"СУММАРНАЯ ТОЧНОСТЬ ПАРСЕРА: {correct}/{checked} = {overall:.1f}%  "
        f"(порог 90%)")

    os.makedirs(config.TEMP_DIR if hasattr(config, "TEMP_DIR") else "temp", exist_ok=True)
    with open("temp/calibrate_log.txt", "w", encoding="utf-8") as f:
        f.write("\n".join(log_lines) + "\n")
    with open("temp/calibrate_results.json", "w", encoding="utf-8") as f:
        json.dump({"overall_pct": round(overall, 2), "threshold_pct": 90.0,
                   "kind": kind_stats, "fields": field_stats, "cases": results},
                  f, ensure_ascii=False, indent=2)

    if overall < 90.0:
        out("ПРОВАЛЕНО: точность парсера ниже 90% — правьте parse_race_answer/промпт.")
        sys.exit(1)
    out("OK: парсер калиброван (≥90%).")
    sys.exit(0)


if __name__ == "__main__":
    main()
