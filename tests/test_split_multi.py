# -*- coding: utf-8 -*-
"""Офлайн-регресс дробления многобумажных сообщений.

Раньше сообщение с 2+ бумагами парковалось ЦЕЛИКОМ и терялось. Теперь text-ветка
дробит его: абзацы → строки/предложения; делимый кусок идёт по точному однократному
пути (судья + коммит на каждый), неразделимый атом паркуется по составному id
{msg_id}:{абзац}:{строка}. Всё внешнее (Laya/LM/Omni/файлы) — стабы, сети нет.

Проверяем три слоя:
  1) чистые дробители _split_paragraphs / _split_lines (главным образом — НЕ режем
     числа 8 500.50 / 12,5 / дату 12.09);
  2) split_and_extract: одиночное сообщение → 1 сегмент seg=None (ноль регресса),
     многобумажное → набор сегментов с верными тикерами, «соответственно» → defer-атом;
  3) stages._extract_judge_commit: судья и коммит на каждый делимый кусок, припаркованный
     атом → add_deferred с составным id, а если не закоммичено НИ-ОДНОГО куска — целое
     сообщение паркуется по числовому msg_id (следующий прогон не дробит заново).

Запуск: python tests/test_split_multi.py"""
import io
import os
import sys

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

from lib import agent, config, stages, working  # noqa: E402

fails = []


def check(name, cond, got=""):
    if cond:
        print(f"  ✓ {name}")
    else:
        print(f"  ✗ {name}  (получено: {got})")
        fails.append(name)


# ---------------------------------------------------------------- 1) дробители текста
print("1) дробители: абзацы и строки (с защитой чисел от разрыва)")
paras = agent._split_paragraphs("$SBER 300\n\n$LKOH 8500\n\nМусор")
check("_split_paragraphs: 3 абзаца по пустой строке", len(paras) == 3, paras)
check("_split_paragraphs: пустые строки не дают пустых кусков",
      all(p.strip() for p in paras), paras)

# перевод строки БЕЗ пустой строки — это ОДИН абзац (иначе «Сбер\nтаргет 300» разъедется)
one = agent._split_paragraphs("Сбер\nтаргет 300")
check("_split_paragraphs: одинарный \\n НЕ граница абзаца", len(one) == 1, one)

lines = agent._split_lines("$SBER 300\n$LKOH 8500")
check("_split_lines: режет по переводу строки", lines == ["$SBER 300", "$LKOH 8500"], lines)

# 🔴 ключевая защита: точка/запятая МЕЖДУ цифрами — не граница предложения
num = agent._split_lines("Таргет 8 500.50, потенциал 12,5% к 12.09")
check("_split_lines: не режет 8500.50 / 12,5 / 12.09 по частям", num == [
    "Таргет 8 500.50, потенциал 12,5% к 12.09"], num)

sents = agent._split_lines("Сбер растёт. Лукойл падает! Газпром стоит?")
check("_split_lines: режет по . ! ? + пробел", len(sents) == 3, sents)

check("_is_defer('deferred')", agent._is_defer("deferred") is True)
check("_is_defer('deferred_race_multi')", agent._is_defer("deferred_race_multi") is True)
check("_is_defer('ok') ложно", agent._is_defer("ok") is False)


# ---------------------------------------------------------------- 2) split_and_extract
# Детерминизм: presence/multi решает keyword-канал (_ISSUER_STEMS + $/#), поэтому
# Laya-стаб делаем безобидным (noul stocks высокий), а count/multi придут из keywords.
print("2) split_and_extract: оркестрация дробления")
config.LAYA_ENABLED = True
config.RACE_BACKEND = "lm"
config.TEXT_BACKEND = "lm"


def _fake_available():
    return True


def _fake_laya_decide(state, questions, model=None, max_len=8192):
    return {"has_bonds": {"noul": 0.05}, "has_stocks": {"noul": 0.9},
            "count": {"choice": "one"}}


agent.laya.available = _fake_available
agent.laya.decide = _fake_laya_decide
agent.extract_bonds = lambda text: []          # облигации в этом тесте не смотрим


def _fake_extract_one(message_text, prompt=None):
    """Гонка-стаб: имя не важно — тикер всё равно канонизирует decision-слой по
    единственному распознанному эмитенту куска. Цена фиксированная."""
    return ({"signals": [{"name": "X", "ticker": "", "target": 300.0,
                          "target_pct": None, "direction": "long", "stop": None,
                          "horizon": None, "dividend": None, "quote": ""}],
             "bonds": [], "multi": False}, "lm")


agent.extract_one = _fake_extract_one

# 2a) одиночное сообщение — НЕ режем: один сегмент seg=None, тот же путь, ноль регресса
segs = agent.split_and_extract("$SBER таргет 300")
check("single: один сегмент", len(segs) == 1, segs)
check("single: seg=None (не резалось)", segs[0]["seg"] is None, segs[0])
check("single: result — dict с 1 сигналом",
      isinstance(segs[0]["result"], dict) and len(segs[0]["result"]["signals"]) == 1,
      segs[0]["result"])

# 2b) два абзаца по бумаге → два делимых сегмента, тикеры канонизированы в SBER/LKOH
two = "$SBER таргет 300\n\n$LKOH таргет 8500"
segs = agent.split_and_extract(two)
ticks = sorted(str((s["result"] or {}).get("signals", [{}])[0].get("ticker"))
               for s in segs if isinstance(s["result"], dict) and s["result"]["signals"])
check("two-para: 2 сегмента", len(segs) == 2, segs)
check("two-para: тикеры SBER и LKOH", ticks == ["LKOH", "SBER"], ticks)

# 2c) один абзац, но 2 строки → абзац multi → дробим на строки, обе делимы
two_lines = "$SBER 300\n$LKOH 8500"
segs = agent.split_and_extract(two_lines)
n_ok = sum(1 for s in segs if isinstance(s["result"], dict) and s["result"]["signals"])
check("para→lines: абзац разбился на 2 делимых строки", n_ok == 2, segs)

# 2d) неразделимая фраза «соответственно» (одна строка, 2 бумаги) → defer-атом с seg
mixed = "$SBER 300\n\nСбер и Лукойл — 300 и 8500 соответственно."
segs = agent.split_and_extract(mixed)
parked = [s for s in segs if s["result"] == "deferred"]
ok = [s for s in segs if isinstance(s["result"], dict) and s["result"]["signals"]]
check("mixed: $SBER-абзац делим", len(ok) == 1, ok)
check("mixed: фраза-«соответственно» → 1 припаркованный атом", len(parked) == 1, parked)
check("mixed: у атома есть координаты (абзац, строка)",
      parked and parked[0]["seg"] is not None, parked and parked[0]["seg"])


# ---------------------------------------------------------------- 3) stages: судья/коммит на кусок
# Оркестрацию проверяем на контролируемом списке сегментов (split уже проверен выше):
# сколько раз зовём судью/коммит и с какими id паркуем.
print("3) stages._extract_judge_commit: гранулярность по кускам")
JUDGED, COMMITTED, DEFERRED = [], [], []


def _stub_judge(seg_text, att, extraction):
    JUDGED.append(seg_text)
    return True, extraction, []


def _stub_commit(msg_id, date, final, source, verified):
    COMMITTED.append((msg_id, [s.get("ticker") for s in final.get("signals", [])]))
    return len(final.get("signals", [])), len(final.get("bonds", []))


def _stub_deferred(id_, reason, date="", text=""):
    DEFERRED.append((id_, reason, bool(text)))
    return True


# точечные подмены модулей, которыми пользуется stages
stages.agent.judge_extraction = _stub_judge
stages.agent.laya_race_enabled = lambda: True
stages.agent.extract_signals = lambda mid, t, a: {"signals": [], "bonds": [], "multi": False}
stages.working.commit = _stub_commit
stages.working.add_deferred = _stub_deferred
stages.runlog.set_ctx = lambda **k: None
stages.runlog.event = lambda *a, **k: None

MSG = {"id": 9999, "date": "2026-10-05", "source": "export"}


def _seg(sig_ticker, text, seg=None):
    ex = {"signals": [{"name": text, "ticker": sig_ticker, "target": 300.0}],
          "bonds": [], "multi": False}
    return {"seg": seg, "text": text, "result": ex, "outcome": "ok"}


# 3a) одиночный не-резанный сегмент → судья 1×, коммит 1×
JUDGED.clear(); COMMITTED.clear(); DEFERRED.clear()
stages.agent.split_and_extract = lambda t: [_seg("SBER", "$SBER 300", seg=None)]
out = stages._extract_judge_commit(MSG, "$SBER 300", "")
check("single: судья 1×", len(JUDGED) == 1, JUDGED)
check("single: коммит 1×", len(COMMITTED) == 1, COMMITTED)
check("single: ничего не припарковано", not DEFERRED, DEFERRED)
check("single: вернул сигнал SBER", out and out["signals"][0]["ticker"] == "SBER", out)

# 3b) 'deferred' одним сегментом (cap/whole) → паркуем ЧИСЛОВЫМ msg_id, None на выход
JUDGED.clear(); COMMITTED.clear(); DEFERRED.clear()
stages.agent.split_and_extract = lambda t: [
    {"seg": None, "text": t, "result": "deferred", "outcome": "deferred"}]
out = stages._extract_judge_commit(MSG, "много", "")
check("whole-defer: судью не гоняем", not JUDGED, JUDGED)
check("whole-defer: парковка по числовому id", DEFERRED and DEFERRED[0][0] == 9999, DEFERRED)
check("whole-defer: вернул None", out is None, out)

# 3c) два делимых куска + один припаркованный атом → судья 2×, коммит 2×, defer по композиту
JUDGED.clear(); COMMITTED.clear(); DEFERRED.clear()
stages.agent.split_and_extract = lambda t: [
    _seg("SBER", "$SBER 300", seg=(0, None)),
    _seg("LKOH", "$LKOH 8500", seg=(1, None)),
    {"seg": (2, 0), "text": "Сбер и Лукойл соответственно", "result": "deferred",
     "outcome": "deferred"},
]
out = stages._extract_judge_commit(MSG, "сложный текст", "")
check("mixed: судья ровно на 2 делимых куска", len(JUDGED) == 2, JUDGED)
check("mixed: коммит ровно на 2 делимых куска", len(COMMITTED) == 2, COMMITTED)
check("mixed: припаркован 1 атом", len(DEFERRED) == 1, DEFERRED)
check("mixed: композитный id атома = '9999:2:0'",
      DEFERRED and DEFERRED[0][0] == "9999:2:0", DEFERRED)
check("mixed: id атома — строка (не перепутается с числовым msg_id)",
      DEFERRED and isinstance(DEFERRED[0][0], str), DEFERRED)
check("mixed: текст атома сохранён", DEFERRED and DEFERRED[0][2] is True, DEFERRED)
check("mixed: агрегат для MOEX-трека = 2 сигнала", out and len(out["signals"]) == 2, out)

# 3d) НИ-ОДНОГО куска не делимо → паркуем атомы И целое по числовому id (idempotency skip)
JUDGED.clear(); COMMITTED.clear(); DEFERRED.clear()
stages.agent.split_and_extract = lambda t: [
    {"seg": (0, 0), "text": "A и B соответственно", "result": "deferred", "outcome": "deferred"},
    {"seg": (1, 0), "text": "C и D вместе", "result": "deferred", "outcome": "deferred"},
]
out = stages._extract_judge_commit(MSG, "неделимыйdigest", "")
ids = [d[0] for d in DEFERRED]
check("all-parked: оба атома припаркованы по композиту",
      "9999:0:0" in ids and "9999:1:0" in ids, ids)
check("all-parked: целое сообщение тоже припарковано по числовому id",
      9999 in ids, ids)
check("all-parked: ни судьи, ни коммита", not JUDGED and not COMMITTED, (JUDGED, COMMITTED))
check("all-parked: вернул None", out is None, out)


# ---------------------------------------------------------------- итог
print("=" * 60)
if fails:
    print(f"ПРОВАЛЕНО проверок: {len(fails)} → {fails}")
    sys.exit(1)
print("Дробление многобумажных сообщений: все проверки прошли (офлайн).")
sys.exit(0)
