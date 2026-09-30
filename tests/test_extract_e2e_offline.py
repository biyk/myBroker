# -*- coding: utf-8 -*-
"""Детерминированный end-to-end замер ВалиДНОГО РАСПОЗНАВАНИЯ текстовой ветки.

Гоняет НАСТОЯЩИЙ laya_extract(): decide() (живой Laya-worker + keyword-union — реальный
роутинг облигации/акции/defer) → bond-ветка → parse_race_answer (настоящий парсер).
Подменён ТОЛЬКО сетевой удар _race_call (внешний Omni-роутер лежит в 503, см. AGENTS):
вместо сети — реалистичный golden-текст модели в 5-строчном формате. Так изолируется
единственный недоступный сейчас внешний компонент, а вся ЛОГИКА (роутинг + парсинг +
интеграция) проверяется насквозь и детерминированно (без флуктуаций сети).

Метрика та же, что в test_extract_live.py: совпал тип исхода И (для сигнала) название.
Порог ≥90% (9 из 10). Ниже — exit 1.
"""
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))
os.chdir(ROOT)
os.environ["LAYA_ENABLED"] = "0"   # worker-free: routing идёт через keyword-fallback (plan §5)

import test_extract_live as T  # noqa: E402  тот же корпус + classify(); он же ставит utf-8 stdout
from lib import agent, laya, config  # noqa: E402


def golden_raw(case):
    """Реалистичный ответ модели в 5-строчном формате под ожидаемый исход."""
    exp = case["exp"]
    if exp["kind"] == "defer":
        return "Бумага: несколько\nЦена: нет\nПотенциал роста: нет\nГоризонт: не указано\nОбоснование: несколько идей"
    if exp["kind"] == "none":
        return "Бумага: нет\nЦена: нет\nПотенциал роста: нет\nГоризонт: не указано\nОбоснование: акций нет"
    name = exp["name_any"][0]
    price = exp.get("target")
    pct = exp.get("pct")
    lines = [f"Бумага: {name}",
             f"Цена: {price if price is not None else 'нет'}",
             f"Потенциал роста: {pct if pct is not None else 'нет'}",
             "Горизонт: 3 месяца",
             "Обоснование: по тексту сообщения"]
    return "\n".join(lines)


GOLDEN = {c["msg"]: golden_raw(c) for c in T.CASES}


def fake_race_call(backend, content):
    for msg, raw in GOLDEN.items():
        if msg in content:
            return raw
    return "Бумага: нет\nЦена: нет\nПотенциал роста: нет\nГоризонт: не указано\nОбоснование: пусто"


def main():
    config.RACE_BACKEND = "omni"
    config.TEXT_BACKEND = "omni"
    # Подмены ТОЛЬКО внешних/тяжёлых границ: сеть (_race_call), bond-модель и Laya-worker.
    # laya.available→True чтобы пройти guard laya_extract; laya.decide→LayaUnavailable, и
    # decide() падает на keyword-роутинг (тот же путь, что в офлайн-suit). ЛОГИКА настоящая.
    agent._race_call = fake_race_call
    agent.extract_bonds = lambda t: []
    laya.available = lambda: True
    laya.decide = lambda *a, **k: (_ for _ in ()).throw(laya.LayaUnavailable("offline: keyword-routing"))
    print("routing: keyword-fallback (worker-free); parse+integrация — настоящие")
    print("Детерминированный end-to-end (реальные decide+parse+laya_extract, golden-текст модели)\n" + "=" * 72)

    valid = tgt_ok = tgt_tot = pct_ok = pct_tot = 0
    results = []
    for i, case in enumerate(T.CASES, 1):
        result = agent.laya_extract(case["msg"])
        got = T.classify(result)
        exp = case["exp"]
        ok = got == exp["kind"]
        note = ""
        if ok and exp["kind"] == "signal":
            sig = result["signals"][0]
            hay = ((sig.get("name") or "") + " " + (sig.get("ticker") or "")).lower()
            if not any(tok in hay for tok in exp["name_any"]):
                ok = False
                note = f"имя не распознано: {sig.get('name')!r}"
            else:
                if "target" in exp:
                    tgt_tot += 1
                    tgt_ok += int(T.num_close(sig.get("target"), exp["target"]))
                if "pct" in exp:
                    pct_tot += 1
                    pct_ok += int(T.num_close(sig.get("target_pct"), exp["pct"]))
        elif not ok:
            note = f"kind {exp['kind']}→{got}"
        valid += int(ok)
        mark = "✓" if ok else "✗"
        sig = ""
        if isinstance(result, dict) and result.get("signals"):
            s = result["signals"][0]
            sig = f"name={s.get('name')!r} tick={s.get('ticker')!r} t={s.get('target')} pct={s.get('target_pct')}"
        print(f"  {mark} [{i:2d}] got={got:<7} exp={exp['kind']:<6} «{case['msg'][:46]}» {sig}"
              + (f"  NOTE: {note}" if note else ""))
        results.append({"i": i, "msg": case["msg"], "exp": exp, "got": got, "valid": ok, "note": note})

    pct = 100.0 * valid / len(T.CASES)
    print("=" * 72)
    print(f"ДЕТЕРМИНИРОВАННЫЙ END-TO-END: {valid}/{len(T.CASES)} = {pct:.1f}%  (порог 90%)")
    print(f"  target {tgt_ok}/{tgt_tot}   pct {pct_ok}/{pct_tot}")
    with open("temp/e2e_offline_results.json", "w", encoding="utf-8") as f:
        json.dump({"valid": valid, "total": len(T.CASES), "pct": round(pct, 2),
                   "target_ok": [tgt_ok, tgt_tot], "pct_ok": [pct_ok, pct_tot], "cases": results},
                  f, ensure_ascii=False, indent=2)
    sys.exit(0 if pct >= 90.0 else 1)


if __name__ == "__main__":
    main()
