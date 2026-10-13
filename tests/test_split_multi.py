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
import time

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

from lib import agent, config, metrics, stages, working  # noqa: E402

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
    if JUDGE_SLEEP[0]:
        # имитация дорогого куска при мёртвом роутере: очередь на `_lm_lock` стоит
        # десятки секунд, и именно из-за этого цикл кусков становился бесконечным
        time.sleep(JUDGE_SLEEP[0])
    return True, extraction, []


JUDGE_SLEEP = [0.0]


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


# 3e) 🔴 БЮДЖЕТ ВЕТКИ ДРОБЛЕНИЯ (замер 13.10, logs/run_20261013_170545: msg 2913 с 3+
# кусками шёл 540с+ и не заканчивался, потому что каждый кусок = своя гонка+судья+
# коммит, а при мёртвом роутере ещё и своя очередь на глобальный `_lm_lock`).
# MESSAGE_BUDGET_SEC=0 — старое поведение, ноль регресса: обработка идёт сколько кусков
# есть, ничего не паркуется по времени.
print("3e) MESSAGE_BUDGET_SEC=0 — бюджет выключен, старые границы")
JUDGED.clear(); COMMITTED.clear(); DEFERRED.clear()
old_msg_budget, old_seg_min = config.MESSAGE_BUDGET_SEC, config.SEGMENT_MIN_USEFUL_SEC
config.MESSAGE_BUDGET_SEC = 0
config.RACE_BACKEND = "lm"
stages.agent.split_and_extract = lambda t: [
    _seg("SBER", "$SBER 300", seg=(0, 0)),
    _seg("LKOH", "$LKOH 8500", seg=(1, 0)),
    _seg("GAZP", "$GAZP 130", seg=(2, 0)),
]
out = stages._extract_judge_commit(MSG, "три бумаги", "")
check("бюджет выключен: все 3 куска прошли судьей", len(JUDGED) == 3, JUDGED)
check("бюджет выключен: все 3 куска закоммичены", len(COMMITTED) == 3, COMMITTED)
check("бюджет выключен: по времени ничего не припарковано", not DEFERRED, DEFERRED)

# 3f) крошечный бюджет с первого куска: ни одного удара модели, ВСЕ делимые куски
# припаркованы составными id и сообщение попало в список адресного перепрогона.
print("3f) бюджет исчерпан до первого куска: паркуем всё, модель не зовём")
JUDGED.clear(); COMMITTED.clear(); DEFERRED.clear()
before_park = metrics.get("message_budget_parks")
config.MESSAGE_BUDGET_SEC = 1
config.SEGMENT_MIN_USEFUL_SEC = 60        # left всегда < 60 → с первого куска нечего начинать
stages.agent.split_and_extract = lambda t: [
    _seg("SBER", "$SBER 300", seg=(0, 0)),
    _seg("LKOH", "$LKOH 8500", seg=(1, 0)),
]
out = stages._extract_judge_commit(MSG, "две бумаги", "")
ids = [d[0] for d in DEFERRED]
check("бюджет исчерпан: судью не гоняем ни разу", not JUDGED, JUDGED)
check("бюджет исчерпан: ни одного коммита", not COMMITTED, COMMITTED)
check("бюджет исчерпан: ОБА куска припаркованы составными id (не потеряны)",
      "9999:0:0" in ids and "9999:1:0" in ids, ids)
check("бюджет исчерпан: причина парковки называет бюджет, а не «несколько бумаг»",
      all("MESSAGE_BUDGET_SEC" in (d[1] or "") for d in DEFERRED if d[0] != 9999), ids)
check("бюджет исчерпан: msg_id добавлен в список перепрогона (после починки роутера)",
      9999 in stages.degraded_msg_ids(), str(sorted(stages.degraded_msg_ids())))
check("метрика message_budget_parks +1",
      metrics.get("message_budget_parks") >= before_park + 1,
      str(metrics.get("message_budget_parks")))

# 3g) бюджет кончился ПОСРЕДИ цикла: первый кусок успел, остальные — в парковку.
print("3g) бюджет кончился между кусками: что успело — то закоммичено")
JUDGED.clear(); COMMITTED.clear(); DEFERRED.clear()
config.MESSAGE_BUDGET_SEC = 1
config.SEGMENT_MIN_USEFUL_SEC = 0.5
JUDGE_SLEEP[0] = 0.6
stages.agent.split_and_extract = lambda t: [
    _seg("SBER", "$SBER 300", seg=(0, 0)),
    _seg("LKOH", "$LKOH 8500", seg=(1, 0)),
    _seg("GAZP", "$GAZP 130", seg=(2, 0)),
]
out = stages._extract_judge_commit(MSG, "три бумаги", "")
JUDGE_SLEEP[0] = 0.0
config.MESSAGE_BUDGET_SEC, config.SEGMENT_MIN_USEFUL_SEC = old_msg_budget, old_seg_min
ids = [d[0] for d in DEFERRED]
check("частичный бюджет: первый кусок обработан", len(COMMITTED) == 1, COMMITTED)
check("частичный бюджет: остальные куски НЕ ушли в модель", len(JUDGED) == 1, JUDGED)
check("частичный бюджет: хвост припаркован составными id",
      "9999:1:0" in ids and "9999:2:0" in ids, ids)
check("частичный бюджет: сигнал первого куска всё равно виден MOEX-треку",
      out and [s["ticker"] for s in out["signals"]] == ["SBER"], out)


# ---------------------------------------------------------------- итог
print("=" * 60)
if fails:
    print(f"ПРОВАЛЕНО проверок: {len(fails)} → {fails}")
    sys.exit(1)
print("Дробление многобумажных сообщений: все проверки прошли (офлайн).")
sys.exit(0)
