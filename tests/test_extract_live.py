# -*- coding: utf-8 -*-
"""Живой end-to-end замер ВалиДНОГО РАСПОЗНАВАНИЯ текстовой ветки laya_extract.

Гоняем НАСТОЯЩИЙ пайплайн: laya_extract() = decide() (Laya+keyword-union: роутинг
облигации/акции/сколько → defer) → bond-ветка → текстовая гонка-извлечение (Omni
auto/fast; LM-нога qwen3.6 сейчас даёт CoT-мусор, см. AGENTS «ЗАМЕРЫ»).

Метрика «валидное распознавание» (строгая, по типу исхода И по имени, если сигнал):
  • expected signal → laya_extract вернул ≥1 сигнал И название/тикер угадан;
  • expected defer  → вернул 'deferred' (несколько эмитентов → отложка);
  • expected none   → вернул dict с signals==[] (ничего не выдумал);
  • 'fallback'(None) = новая ветка не справилась → считаем НЕвалидным (честно).

Порог: ≥90% валидных (9 из 10). Ниже — exit 1.
Запуск:
    python tests/test_extract_live.py            # 1 проход по всему корпусу
    python tests/test_extract_live.py --reps 3   # 3 независимых промера (разные выборки)
    python tests/test_extract_live.py --n 5      # только первые 5 случаев (быстрая прикидка)
Лог temp/live_log.txt, результаты temp/live_results.json (агрегат по проходам).
"""
import io
import json
import os
import sys
import time

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)
os.environ["LAYA_ENABLED"] = "1"     # реальный decision-слой (не заглушка)

from lib import agent, config  # noqa: E402

# Боевой бэкенд извлечения. По умолчанию Omni auto/fast. Чтобы graded-прогнать
# LM-ногу (non-CoT phi-3) в обход мёртвого роутера — LIVE_RACE_BACKEND=lm.
_BACKEND = os.getenv("LIVE_RACE_BACKEND", "omni")
config.TEXT_BACKEND = "lm" if _BACKEND == "lm" else "omni"
config.RACE_BACKEND = _BACKEND

# Корпус: msg — реальное сообщение; exp.kind — ожидаемый исход; name_any — допустимые
# подстроки названия/тикера (без учёта регистра); target/pct — ожидаемые числа (строже).
CASES = [
    {"msg": "Смотрю на Сбербанк $SBER, таргет 300, апсайд 15%, горизонт 3 месяца.",
     "exp": {"kind": "signal", "name_any": ["сбер", "sber"], "target": 300, "pct": 15}},
    {"msg": "Лукойл покупаю, цель 8500, потенциал +12%, полгода держать.",
     "exp": {"kind": "signal", "name_any": ["лукойл", "lkoh"], "target": 8500, "pct": 12}},
    {"msg": "Газпром недооценён, жду 130 рублей, это лонг на год.",
     "exp": {"kind": "signal", "name_any": ["газпром", "gazp"], "target": 130}},
    {"msg": "Норникель, таргет 15800, потенциал 15%.",
     "exp": {"kind": "signal", "name_any": ["норник", "gmkn"], "target": 15800, "pct": 15}},
    {"msg": "Татнефть $TATN — цель 650, +10%, три месяца.",
     "exp": {"kind": "signal", "name_any": ["татнеф", "tatn"], "target": 650, "pct": 10}},
    {"msg": "X5 rитейл, цель 2400, рост 18% за полгода.",
     "exp": {"kind": "signal", "name_any": ["x5"], "target": 2400, "pct": 18}},
    {"msg": "Озон покупаю по 3800, апсайд 25%.",
     "exp": {"kind": "signal", "name_any": ["озон", "ozon"], "target": 3800, "pct": 25}},
    {"msg": "Магнит, таргет 5200, +8%, горизонт полгода.",
     "exp": {"kind": "signal", "name_any": ["магнит", "mgnt"], "target": 5200, "pct": 8}},
    {"msg": "Шорт по Северстали, цель 400.",
     "exp": {"kind": "signal", "name_any": ["северстал", "chmf"], "target": 400}},
    {"msg": "ФосАгро жду по 7000, потенциал 9%.",
     "exp": {"kind": "signal", "name_any": ["фосагр", "phor"], "target": 7000, "pct": 9}},
    {"msg": "ВТБ считаю сильно недооценённым, цель 40 рублей.",
     "exp": {"kind": "signal", "name_any": ["втб", "vtbr"], "target": 40}},
    {"msg": "Полюс $PLZL пробивает максимум, жду 11000.",
     "exp": {"kind": "signal", "name_any": ["полюс", "plzl"], "target": 11000}},
    {"msg": "Три идеи сразу: Сбербанк, Лукойл и Газпром — все растут.",
     "exp": {"kind": "defer"}},
    {"msg": "Держу в портфеле Норникель и Полиметалл, оба интересны.",
     "exp": {"kind": "defer"}},
    {"msg": "Купил ОФЗ 26238 с купоном 9%, акций тут нет.",
     "exp": {"kind": "none"}},
    {"msg": "Сегодня рынок абсолютно скучный, никаких идей.",
     "exp": {"kind": "none"}},
]


def classify(result):
    """Привести возврат laya_extract к типу исхода."""
    if result == "deferred":
        return "defer"
    if result is None:
        return "fallback"
    if isinstance(result, dict):
        if result.get("multi"):
            return "defer"
        if result.get("signals"):
            return "signal"
        return "none"
    return "fallback"


def grade(case, result):
    exp = case["exp"]
    got = classify(result)
    if got != exp["kind"]:
        return False, got, f"kind {exp['kind']}→{got}"
    if exp["kind"] == "signal":
        sig = result["signals"][0]
        hay = ((sig.get("name") or "") + " " + (sig.get("ticker") or "")).lower()
        if not any(tok in hay for tok in exp["name_any"]):
            return False, got, f"имя не распознано: name={sig.get('name')!r} ticker={sig.get('ticker')!r}"
    return True, got, ""


def num_close(a, b):
    return a is not None and b is not None and abs(float(a) - float(b)) <= abs(float(b)) * 0.001 + 1e-6


def run_rep(rep, cases, out):
    valid = 0
    tgt_ok = tgt_tot = pct_ok = pct_tot = 0
    results = []
    out(f"\n===== ПРОХОД #{rep}  ({len(cases)} случаев, Omni={config.RACE_MODEL_OMNI}) =====")
    for i, case in enumerate(cases, 1):
        t = time.time()
        try:
            result = agent.laya_extract(case["msg"])
        except Exception as e:
            result, _ = None, out
        dt = time.time() - t
        ok, got, note = grade(case, result)
        valid += int(ok)
        exp = case["exp"]
        if exp["kind"] == "signal" and ok:
            sig = result["signals"][0]
            if "target" in exp:
                tgt_tot += 1
                tgt_ok += int(num_close(sig.get("target"), exp["target"]))
            if "pct" in exp:
                pct_tot += 1
                pct_ok += int(num_close(sig.get("target_pct"), exp["pct"]))
            nm = f"name={sig.get('name')!r} tick={sig.get('ticker')!r} t={sig.get('target')} pct={sig.get('target_pct')}"
        else:
            nm = ""
        mark = "✓" if ok else "✗"
        out(f"  {mark} [{i:2d}] {dt:5.1f}s kind={got:<7} exp={exp['kind']:<6} «{case['msg'][:46]}»"
            + (f"  | {nm}" if nm else "") + (f"   NOTE: {note}" if note else ""))
        results.append({"i": i, "msg": case["msg"], "exp": exp, "got_kind": got,
                        "valid": ok, "note": note, "sec": round(dt, 1), "result": result})
    pct = 100.0 * valid / len(cases)
    out(f"  ПРОХОД #{rep}: ВАЛИДНЫХ {valid}/{len(cases)} = {pct:.1f}%"
        + (f"  | target {tgt_ok}/{tgt_tot}  pct {pct_ok}/{pct_tot}" if tgt_tot else ""))
    return {"rep": rep, "valid": valid, "total": len(cases), "pct": round(pct, 2),
            "target_ok": [tgt_ok, tgt_tot], "pct_ok": [pct_ok, pct_tot], "cases": results}


def main():
    n = len(CASES)
    if "--n" in sys.argv:
        n = int(sys.argv[sys.argv.index("--n") + 1])
    reps = int(sys.argv[sys.argv.index("--reps") + 1]) if "--reps" in sys.argv else 1
    cases = CASES[:n]

    log = []

    def out(s=""):
        print(s, flush=True)
        log.append(s)

    # Decision-слой: реальный Laya-worker; если он НЕ поднялся на машине (OOM/torch —
    # см. AGENTS «ЗАМЕРЫ»), включаем ЧЕСТНЫЙ фолбэк: laya.available→True (пройти guard)
    # и laya.decide→LayaUnavailable, чтобы decide() упал на keyword-роутинг. Тогда
    # laya_extract гоняет РЕАЛЬНУЮ текстовую ногу (phi-3) сквозь настоящую оркестрацию
    # (parse + classifier-authoritative repair) — меряется именно она.
    laya_live = agent.laya.available()
    out(f"laya.available() = {laya_live}")
    _force_kw = os.getenv("LIVE_FORCE_KEYWORD_ROUTING") == "1"
    if (not laya_live) or _force_kw:
        reason = ("по env LIVE_FORCE_KEYWORD_ROUTING" if _force_kw
                  else "Laya недоступна (OOM/torch) → decision = keyword-роутинг")
        agent.laya.available = lambda: True

        def _unavailable(*_a, **_k):
            raise agent.laya.LayaUnavailable("тест: decision = keyword-роутинг")
        agent.laya.decide = _unavailable
        out(f"⚠ ROUTING: {reason}; ИЗВЛЕЧЕНИЕ — реальная сеть ({_BACKEND}).")

    reps_res = [run_rep(r, cases, out) for r in range(1, reps + 1)]

    out("\n" + "=" * 72)
    tot_valid = sum(r["valid"] for r in reps_res)
    tot_cases = sum(r["total"] for r in reps_res)
    overall = 100.0 * tot_valid / tot_cases
    for r in reps_res:
        out(f"  проход #{r['rep']}: {r['valid']}/{r['total']} = {r['pct']}%")
    out(f"ИТОГО за {reps} проходов: {tot_valid}/{tot_cases} = {overall:.1f}%  (порог 90%)")
    worst = min(r["pct"] for r in reps_res)
    out(f"Худший проход: {worst}%  (нужен каждый ≥90%)")

    with open("temp/live_log.txt", "w", encoding="utf-8") as f:
        f.write("\n".join(log) + "\n")
    with open("temp/live_results.json", "w", encoding="utf-8") as f:
        json.dump({"reps": reps_res, "overall_pct": round(overall, 2),
                   "worst_rep_pct": worst, "threshold": 90.0}, f, ensure_ascii=False, indent=2)

    sys.exit(0 if (overall >= 90.0 and worst >= 90.0) else 1)


if __name__ == "__main__":
    main()
