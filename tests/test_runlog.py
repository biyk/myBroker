# -*- coding: utf-8 -*-
"""Офлайн-тест lib/runlog: tee-лог, JSONL-события, нитевой контекст, ротация.

Ничего сетевого: проверяем механику журнала, а не модели. Гоняем реальный
laya_extract с подменёнными границами (Laya-воркер и сеть), чтобы убедиться:
исход пишется на КАЖДОМ выходе ветки, включая ранние.

Запуск: python tests/test_runlog.py
"""
import io
import json
import os
import sys
import threading

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from lib import config, runlog  # noqa: E402

WORK = os.path.join(config.TEMP_DIR, "runlog_test")
fails = []


def check(cond, what):
    print(("  ✓ " if cond else "  ✗ ") + what)
    if not cond:
        fails.append(what)


# ── изолированный каталог логов
if os.path.isdir(WORK):
    for f in os.listdir(WORK):
        os.remove(os.path.join(WORK, f))
config.LOG_DIR = WORK
config.LOG_ENABLED = True
config.LOG_KEEP_RUNS = 3
config.LOG_RAW = True

print("1) старт лога: файлы + tee")
stem = runlog.start(context={"probe": 1})
check(bool(stem), f"поднят stem {stem}")
check(os.path.exists(runlog.log_path()), ".log создан")
check(os.path.exists(runlog.jsonl_path()), ".jsonl создан")
check(os.path.exists(os.path.join(WORK, stem + ".run")), ".run (маркер запуска) создан")
check(open(os.path.join(WORK, "LATEST"), encoding="utf-8").read().strip() == stem,
      "LATEST указывает на этот прогон")

print("\n2) print идёт и в консоль, и в файл")
print("ТЕСТ-СТРОКА-В-ЛОГ")
runlog.finish("probe")           # закрываем, чтобы буфер лёг на диск
log_txt = open(os.path.join(WORK, f"{stem}.log"), encoding="utf-8").read()
check("ТЕСТ-СТРОКА-В-ЛОГ" in log_txt, "tee записал print в файл прогона")

print("\n3) события: ts/thread/kind + нитевой контекст + полная без-обрезки строка")
runlog.start(context={"probe": 2})
long = "Бумага: " + "Х" * 500
runlog.set_ctx(msg_id=424242, pass_kind="text")
runlog.event("probe_event", n_signals=1, huge=long)
runlog.raw("lm", None, long, parsed_ok=True, stage="race")   # msg_id явно не передаём
runlog.event("probe_after_none", outcome="ok")
# поле с именем, совпадающим с параметром event(kind=...), не должно ронять прогон
runlog.event("attach_parsed", kind="vision", chars=10)
runlog.finish("probe2")
events = [json.loads(l) for l in open(os.path.join(WORK, f"{runlog.runs()[0]}.jsonl"),
                                     encoding="utf-8") if l.strip()]
ev = [e for e in events if e.get("kind") == "probe_event"]
check(len(ev) == 1, "событие записано")
check(ev[0].get("msg_id") == 424242, "нитевой контекст подмешан в событие")
check(ev[0].get("huge") == long, "длинное поле записано БЕЗ обрезки")
# 🔴 КОНСОЛЬ ТАКЖЕ БЕЗ ОБРЕЗКИ (замер 13.10, logs/run_20261013_162933): в `_live_line`
# сидело `v[:117] + '...'`, и причина отказа роутера обрывалась на середине —
# «[raw] error=… Read timed ou...». JSONL целый, но человек смотрит на консоль.
line = runlog._live_line("raw", {"stage": "race", "error": long})
check(long in line and "..." not in line,
      "строка консоли не обрезает длинные поля")
rawev = [e for e in events if e.get("kind") == "raw"]
check(rawev and rawev[0].get("msg_id") == 424242,
      "raw без явного msg_id не затёр контекст нити")
check(rawev and rawev[0].get("text") == long, "сырой ответ полон")
ap = [e for e in events if e.get("kind") == "attach_parsed"]
check(ap and ap[0].get("parse_kind") == "vision",
      "поле kind сохранено как parse_kind и не затёрло тип события")

print("\n4) None-поле не затирает контекст, а явное — перекрывает")
runlog.start(context={"probe": 3})
runlog.set_ctx(msg_id=1)
runlog.event("k1", msg_id=None)
runlog.event("k2", msg_id=2)
runlog.finish("probe3")
last = runlog.runs()[0]
evs = {e["kind"]: e for e in runlog.read_events(last)}
check(evs["k1"].get("msg_id") == 1, "msg_id=None оставил контекст (1)")
check(evs["k2"].get("msg_id") == 2, "явный msg_id перекрывает (2)")

print("\n5) ротация: храним LOG_KEEP_RUNS")
for _ in range(5):
    s = runlog.start()
    runlog.event("x")
    runlog.finish("ok")
check(len(runlog.runs()) <= config.LOG_KEEP_RUNS,
      f"старые прогоны удалены: {len(runlog.runs())} ≤ {config.LOG_KEEP_RUNS}")

print("\n6) инертность: до start() и при LOG_ENABLED=0 — никаких падений")
saved, runlog._stem, runlog._jsonl = runlog._stem, None, None
try:
    runlog.event("no_stem")
    runlog.raw("lm", 1, "text")
    check(True, "вызов без поднятого лога не уронил процесс")
finally:
    runlog._stem = saved

print("\n7) laya_extract пишет исход на каждом выходе (реальная оркестрация, сеть/worker подменены)")
from lib import agent, laya  # noqa: E402

# Laya-воркер и сеть подменены: decide() идёт через keyword-фолбэк, race-вызов —
# фиксированным текстом. Это даёт ВСЕ ранние выходы ветки без сети.
config.LAYA_ENABLED = True
laya.available = lambda: True
agent.laya.available = lambda: True


def fake_decide(text):
    return agent._keyword_decision(text)


agent.decide = fake_decide

# 7a: шум без эмитента → noise_gate (или empty)
agent.extract_bonds = lambda t: []
s = runlog.start()
runlog.set_ctx(msg_id=7001)
res = agent.laya_extract("скучный рынок, никаких идей")
kind_of = {}
for e in runlog.read_events(s):
    if e.get("kind") == "laya_extract":
        kind_of["noise"] = e
runlog.finish("ok")
check("noise" in kind_of, "безымянный текст всё равно записан в журнал")
check(kind_of.get("noise", {}).get("outcome") in ("noise_gate", "empty"),
      f"исход безымянного текста: {kind_of.get('noise', {}).get('outcome')}")

# 7b: гонка не дала формата, классификатор подтвердил сингл → ok_repair_single
def bad_race(backend, content):
    return "полная чушь без ключей"


agent._race_call = bad_race
s = runlog.start()
runlog.set_ctx(msg_id=7002)
res = agent.laya_extract("$SBER таргет 300")
evs = [e for e in runlog.read_events(s) if e.get("kind") == "laya_extract"]
runlog.finish("ok")
outcome = evs[0].get("outcome") if evs else None
check(outcome in ("ok_repair_single", "ok_ticker_canonized", "ok"),
      f"подтверждённый сингл не потерян: outcome={outcome}")
check(evs and evs[0].get("decision") is not None, "решение классификатора записано целиком")

# 7c: defer (несколько бумаг)
s = runlog.start()
runlog.set_ctx(msg_id=7003)
res = agent.laya_extract("Сбер и Лукойл растут, таргеты 300 и 8500")
evs = [e for e in runlog.read_events(s) if e.get("kind") == "laya_extract"]
runlog.finish("ok")
check(evs and str(evs[0].get("outcome", "")).startswith("deferred"),
      f"несколько бумаг → defer в журнале: {evs and evs[0].get('outcome')}")
check(evs and evs[0].get("defer_reason"), "причина defer подписана")

print("\n8) replay читает то, что написал runlog")
import subprocess  # noqa: E402

# replay — отдельный процесс, поэтому каталог логов передаём через окружение (LOG_DIR)
env = dict(os.environ, LOG_DIR=WORK, PYTHONIOENCODING="utf-8")
last = runlog.runs()[0]
for cmd in (["tail", "--run", last], ["decisions", "--run", last], ["blame", "--run", last]):
    r = subprocess.run([sys.executable, "-m", "lib.replay"] + cmd, capture_output=True,
                       text=True, encoding="utf-8", errors="replace", cwd=ROOT, env=env)
    seen = r.returncode == 0 and "Журналов нет" not in (r.stdout or "")
    check(seen, f"python -m lib.replay {' '.join(cmd)} → exit {r.returncode}")
    if not seen:
        print("      stdout:", (r.stdout or "")[:300])
        print("      stderr:", (r.stderr or "")[:500])

r = subprocess.run([sys.executable, "-m", "lib.replay", "show", "7002"], capture_output=True,
                   text=True, encoding="utf-8", errors="replace", cwd=ROOT, env=env)
ok_show = r.returncode == 0 and "laya_extract" in (r.stdout or "")
check(ok_show, f"replay show разворачивает цепочку msg_id 7002 (exit={r.returncode})")
if not ok_show:
    print("      stdout:", (r.stdout or "")[:400])
    print("      stderr:", (r.stderr or "")[:600])
    print("      доступные прогоны:", runlog.runs())

print("\n9) LOG_ENABLED=0 — лог не поднимается")
config.LOG_ENABLED = False
runlog._stem = None
runlog._active = False
check(runlog.start() is None, "start() вернул None при выключенном журнале")
runlog._stem = None
runlog._active = False
config.LOG_ENABLED = True

print("\n10) tee не склеивает строки разных нитей (разбор зависаний читается построчно)")
# Настоящий баг из боевого журнала (logs/run_20261009_145506.log:33):
#   [attach_worker] attach получил задачу после ожидания 0.0с      [produce] → attach_thread.join() ...
# print(x) = ДВА write(): сам текст и перевод строки. Лок на каждый write() не спасает:
# между ними влезает чужая целая строка. Провераем именно это — много нитей печатают
# одновременно, и в .log каждая строка обязана лежать одна-в-одну.
runlog.finish("before-tee-check")
stem_t = runlog.start(context={"probe": "tee"})
check(bool(stem_t), f"поднят журнал для tee-проверки ({stem_t})")
NT, NR = 8, 60
bodies = [[f"[{t:02d}] {'АБВГД' * 20} поток-{t} строка-{i:03d}" for i in range(NR)]
          for t in range(NT)]


def spam(t):
    for line in bodies[t]:
        print(line, flush=True)


ths = [threading.Thread(target=spam, args=(t,), name=f"tee{t}") for t in range(NT)]
for th in ths:
    th.start()
for th in ths:
    th.join()
runlog.finish("tee-check")
tee_txt = open(os.path.join(WORK, f"{stem_t}.log"), encoding="utf-8").read().splitlines()
tee_lines = [l for b in bodies for l in b]
glued = [l for l in tee_txt if l.count("поток-") > 1]
lost = [l for l in tee_lines if l not in tee_txt]
check(not glued, f"ни одна строка не склеена с чужой (склеек: {len(glued)})")
check(not lost, f"все {len(tee_lines)} строк дошли целиком (потерь: {len(lost)})")
if glued:
    print("      примеры склеек:")
    for g in glued[:5]:
        print("      |", g)
if lost:
    print("      примеры потерь:")
    for l in lost[:5]:
        print("      |", l)

print("\n" + "=" * 70)
if os.path.isdir(WORK):
    for f in os.listdir(WORK):
        try:
            os.remove(os.path.join(WORK, f))
        except OSError:
            pass
if fails:
    print(f"ПРОВАЛОВ {len(fails)}:")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("RUNLOG: всё зелёное")
