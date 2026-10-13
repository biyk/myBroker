"""Регрессия на замок TARGETS / working.json (problems.md §1.1, §1.7).

Главный кейс — «lost update»: два процесса правят один TARGETS-файл (ручный
`check_signal.py` во время прогона пайплайна). Без замка второй писатель кладёт своей
версией весь файл, и уровни первого исчезают молча. Тот же кейс прогоняется с
заглушённым замком (NO_LOCK=1) — это доказательство, что проверка красная именно на
отсутствие лока, а не зелёная по случайности.

Запуск:  $env:PYTHONIOENCODING='utf-8'; python temp/test_targets_lock.py
Код возврата 0 — всё зелёное; 1 — есть упавшие проверки.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from lib import config, fslock, metrics, targets, working  # noqa: E402

CHILD = os.path.join(ROOT, "tests", "_lock_child.py")
READER = os.path.join(ROOT, "tests", "_lock_reader.py")
SLEEPER = os.path.join(ROOT, "tests", "_lock_sleeper.py")
WRITERS = 15          # уровней на процесс в «гонке»
READER_SECONDS = 5    # сколько секунд читатель долбит файл поперёк гонки
FAILED = []
CRASH = {}            # ticker -> что упало во время гонки
READER_INFO = {}      # ticker -> итог читателя (чтений, ошибок, максимум уровней)


def check(cond, msg):
    print(("  ✓ " if cond else "  ✗ ") + msg, flush=True)
    if not cond:
        FAILED.append(msg)


def say(msg):
    print(msg, flush=True)


def bump(name):
    """Сколько раз счётчик метрики вырос с прошлого вызова."""
    now = metrics.get(name, 0)
    prev = getattr(bump, "prev", {})
    setattr(bump, "prev", dict(prev, **{name: now}))
    return now - prev.get(name, 0)


# ------------------------------------------------------------------ инфраструктура теста
WORK = tempfile.mkdtemp(prefix="lock_test_", dir=os.path.join(ROOT, "temp"))
TARGETS_DIR = os.path.join(WORK, "TARGETS")
config.TARGETS_DIR = TARGETS_DIR
config.TEMP_DIR = os.path.join(WORK, "temp")
config.LOCK_FILE = os.path.join(WORK, "working.json.lock")
os.makedirs(config.TEMP_DIR, exist_ok=True)


def precreate(ticker, max_lines=1000):
    """Файл из боевого шаблона, но с капом побольше: в гонке нам важно не терять
    уровни из-за вытеснения, а проверить именно атомарность правки."""
    targets.create_if_missing(ticker)
    fp = targets._path(ticker)
    lines, eol = targets._read_lines(fp)
    lines = [l.replace("local MAX_LINES = 10", f"local MAX_LINES = {max_lines}") for l in lines]
    targets._write_lines(fp, lines, eol)


def spawn_writer(target_dir, base, ticker, count, no_lock, log_base):
    env = dict(os.environ, PYTHONIOENCODING="utf-8", CHILD_LOCK_TIMEOUT="20")
    if no_lock:
        env["NO_LOCK"] = "1"
    else:
        env.pop("NO_LOCK", None)
    # stdout в файл, а не в pipe: зависший писатель должен оставлять стек и счётчики,
    # а не блокироваться на переполненном буфере pipe
    out = open(os.path.join(WORK, f"{log_base}.out"), "w", encoding="utf-8")
    p = subprocess.Popen(
        [sys.executable, CHILD, target_dir, str(base), ticker, str(count),
         config.TEMP_DIR, os.path.join(WORK, f"{log_base}.log")],
        stdout=out, stderr=subprocess.STDOUT, env=env)
    return p, out


def race(no_lock, ticker):
    """Два процесса правят и один читает тот же файл.
    Возвращает (ожидалось, нашлось, секунды, застряли)."""
    d = os.path.join(WORK, ticker)
    os.makedirs(d, exist_ok=True)
    config.TARGETS_DIR = d
    precreate(ticker)
    procs, outs = [], []
    t0 = time.time()
    # читатель долбит файл во время записи: на Windows открытая на чтение ручка —
    # типичная причина PermissionError у os.replace писателя
    rd = open(os.path.join(WORK, f"{ticker}-R.out"), "w", encoding="utf-8")
    outs.append(rd)
    procs.append(subprocess.Popen([sys.executable, READER, d, ticker, str(READER_SECONDS),
                                   config.TEMP_DIR], stdout=rd,
                                  stderr=subprocess.STDOUT,
                                  env=dict(os.environ, PYTHONIOENCODING="utf-8")))
    for base in (1000, 2000):
        p, out = spawn_writer(d, base, ticker, WRITERS, no_lock, f"{ticker}-{base}")
        procs.append(p)
        outs.append(out)
    deadline = t0 + 150
    while time.time() < deadline and any(p.poll() is None for p in procs):
        time.sleep(0.5)
    stuck = [p for p in procs if p.poll() is None]
    for p in stuck:
        p.kill()
    for p in procs:
        p.wait()
    for out in outs:
        out.close()
    dt = time.time() - t0
    CRASH[ticker] = []
    for name in ("R", 1000, 2000):
        p = procs[["R", 1000, 2000].index(name)]
        text = open(os.path.join(WORK, f"{ticker}-{name}.out"),
                    encoding="utf-8", errors="replace").read()
        if p.returncode != 0:
            # без обрезки: доказательство именно в трейсбеке упавшего писателя, а старые
            # первые 700 знаков оставляли его за кадром
            say(f"      ✗ процесс {name} завершился с кодом {p.returncode}: "
                f"{text.strip()}")
        if "PermissionError" in text or "Traceback" in text:
            CRASH[ticker].append(f"{name}: {text.strip()}")
        if name == "R":
            say(f"      читатель: {text.strip()}")
            try:
                READER_INFO[ticker] = json.loads(text.strip().splitlines()[-1])
            except Exception:
                READER_INFO[ticker] = {}
        else:
            # писатель обязан показывать себя ВСЕГДА, а не только когда упал: уровни
            # теряются и при коде 0 (дождался читателя / не дождился и вышел ни с чем)
            say(f"      писатель {name}: {text.strip()}")
    want = {f"race{base}-{i}" for base in (1000, 2000) for i in range(WRITERS)}
    have = {p["auto"] for p in targets.levels(ticker)}
    return want, have, dt, bool(stuck)


def write_lock(path, text, mtime=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="ascii") as f:
        f.write(text)
    if mtime:
        os.utime(path, (mtime, mtime))


def lock_path():
    return fslock.lock_path("targets")


def dead_pid():
    p = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"],
                       capture_output=True, text=True)
    pid = int(p.stdout.strip())
    time.sleep(0.3)          # процесс точно успел завершиться
    return pid


def spawn_sleeper(seconds=30.0):
    p = subprocess.Popen([sys.executable, SLEEPER, str(seconds)],
                         stdout=subprocess.PIPE, text=True, encoding="utf-8")
    return p, int(p.stdout.readline().strip())


# ------------------------------------------------------------------ 0. baseline без замка
say("\n=== 0. ГОНКА БЕЗ ЗАМКА (эталон поломки, должен терять уровни) ===")
want, have, dt, stuck = race(True, "NOLock")
lost = sorted(want - have)
say(f"      потеряно {len(lost)} уровней из {len(want)} за {dt:.1f}с")
if lost:
    say(f"      примеры: {', '.join(lost[:6])} — это и есть тот самый silent data loss")
else:
    say("      ⚠ гонка не воспроизвелась на этой машине (файлы правились по очереди)")
    say("        — проверка ниже всё равно обязательна, просто эталон не показал поломку")
check(not CRASH["NOLock"], "ни писатель, ни читатель не падают рядом друг с другом "
                           "(повторы open/os.replace) — но уровни всё равно теряются")

# ------------------------------------------------------------------ 1. гонка под замком
say("\n=== 1. ГОНКА ПОД ЗАМКОМ (ни один уровень не должен потеряться) ===")
want, have, dt, stuck = race(False, "WITHLock")
lost = sorted(want - have)
extra = sorted(have - want)
check(not stuck, "ни один писатель не завис (ожидание замка bounded)")
check(not CRASH["WITHLock"], "читатель и писатели ужились: ни падений, ни PermissionError")
check(READER_INFO["WITHLock"].get("errors") == [],
      f"читатель прошёл {READER_INFO['WITHLock'].get('reads', 0)} чтений без ошибок")
check(READER_INFO["WITHLock"].get("max_levels", 0) >= 10,
      f"читатель застал уже растущий файл (видел до "
      f"{READER_INFO['WITHLock'].get('max_levels', 0)} уровней) — чтение и запись "
      f"перекрывались по времени, а не по очереди")
check(not lost, f"все {len(want)} уровней на месте (потеряно {len(lost)})")
check(not extra, f"нет чужих/удвоенных sid (лишних {len(extra)})")
check(all(p["de"] == 20991231 for p in targets.levels("WITHLock")), "файл целый: все даты прочитаны")
check(not [f for f in os.listdir(os.path.join(WORK, "WITHLock")) if ".tmp" in f],
      "не осталось временных файлов .tmp")
check(dt < 120, f"оба писателя закончили за {dt:.1f}с (пауза ожидания 50 мс не растянула всё)")

# ------------------------------------------------------------------ 1b. идемпотентность записи
say("\n=== 1b. ИДЕМПОТЕНТНОСТЬ: правка не раздувает файл (ловушка newline=) ===")
config.TARGETS_DIR = TARGETS_DIR
precreate("GROW")
fp = targets._path("GROW")
n0 = len(targets._read_lines(fp)[0])
targets.add_levels("GROW", [(900.0, targets.GREEN, 20260101, 20991231, "grow-1")])
n1 = len(targets._read_lines(fp)[0])
targets.add_levels("GROW", [(901.0, targets.GREEN, 20260101, 20991231, "grow-2")])
n2 = len(targets._read_lines(fp)[0])
check(n1 == n0 + 1 and n2 == n1 + 1, f"строк прибавляется по одной: {n0} -> {n1} -> {n2}")
with open(fp, encoding="utf-8", newline="") as f:
    raw = f.read()
check("\r\r\n" not in raw, "в файле нет двойных переводов «\\r\\r\\n»")
lines, eol = targets._read_lines(fp)
targets._write_lines(fp, lines, eol)
with open(fp, encoding="utf-8", newline="") as f:
    check(f.read() == raw, "перезаписать файл как есть = байт в байт (размер не растёт)")

# ------------------------------------------------------------------ 2. вложенность
say("\n=== 2. ВЛОЖЕННОСТЬ (add_levels внутри замка не должен ждать себя) ===")
config.TARGETS_DIR = TARGETS_DIR
precreate("NEST")
path = lock_path()
t0 = time.time()
with fslock.FileLock("targets"):
    check(os.path.exists(path) and fslock._read_pid(path) == os.getpid(),
          "во время удержания файл замка существует и содержит наш PID")
    added = targets.add_levels("NEST", [(111.0, targets.GREEN, 20260101, 20991231, "nest-1")])
    rules = targets.apply_price_rules("NEST", 200.0, "long")
check(added and len(added) == 1, "вложенный add_levels записал уровень")
check(time.time() - t0 < 2.0, f"вложенность прошла за {time.time() - t0:.2f}с, не за {config.LOCK_TIMEOUT}с")
check(not os.path.exists(path), "после выхода из блока замок снят")

# ------------------------------------------------------------------ 3. мёртвый PID
say("\n=== 3. МЁРТВЫЙ PID: замок сносится, запись выполняется ===")
write_lock(path, str(dead_pid()))
before = bump("lock_stale_cleaned")
with fslock.FileLock("targets", timeout=10):
    check(fslock._read_pid(path) == os.getpid(), "мёртвый замок заменён нашим PID")
check(bump("lock_stale_cleaned") - before >= 1, "метрика lock_stale_cleaned выросла")

# ------------------------------------------------------------------ 4. живой PID
say("\n=== 4. ЖИВОЙ ЧУЖОЙ PID: ждём, файл замка НЕ трогаем ===")
sleeper, spid = spawn_sleeper(30)
write_lock(path, str(spid))
before = bump("lock_stale_cleaned")
t0 = time.time()
try:
    with fslock.FileLock("targets", timeout=1.0):
        check(False, "LockTimeout должен был быть брошен")
except fslock.LockTimeout as e:
    check(True, f"LockTimeout за {time.time() - t0:.2f}с: {e}")
check(os.path.exists(path) and fslock._read_pid(path) == spid,
      "замок живого владельца остался на месте (не украден)")
check(bump("lock_stale_cleaned") - before == 0, "мёртвый замок не «чистился» понапрасну")
sleeper.terminate()
sleeper.wait()
time.sleep(2.5)          # кэш ответов tasklist живёт 2 секунды
before = bump("lock_stale_cleaned")
with fslock.FileLock("targets", timeout=10):
    check(fslock._read_pid(path) == os.getpid(), "после смерти владельца замок взят нами")
check(bump("lock_stale_cleaned") - before >= 1, "смерть владельца распознана (lock_stale_cleaned)")

# ------------------------------------------------------------------ 5. свой PID
say("\n=== 5. СВОЙ PID В ФАЙЛЕ (убитый поток): не ждём сами себя ===")
write_lock(path, str(os.getpid()))
before = bump("lock_own_pid_reclaimed")
with fslock.FileLock("targets", timeout=5):
    check(True, "замок со своим PID перехвачен мгновенно")
check(bump("lock_own_pid_reclaimed") - before >= 1, "метрика lock_own_pid_reclaimed выросла")

# ------------------------------------------------------------------ 6. пустой свежий замок
say("\n=== 6. ПУСТОЙ СВЕЖИЙ ЗАМОК: ждём, а не воруем (дыра старой working.Locked) ===")
write_lock(path, "")
try:
    with fslock.FileLock("targets", timeout=0.6):
        check(False, "LockTimeout должен был быть брошен")
except fslock.LockTimeout:
    check(True, "чужой замок без PID выждал таймаут, а не был украден")
check(os.path.exists(path), "файл замка с непонятным содержимым остался")

# ------------------------------------------------------------------ 7. заброшенный замок
say("\n=== 7. ПУСТОЙ ЗАБРОШЕННЫЙ ЗАМОК (часовой давности): перехватываем ===")
write_lock(path, "", mtime=time.time() - 3600)
before = bump("lock_abandoned_reclaimed")
with fslock.FileLock("targets", timeout=5):
    check(os.path.exists(path) and fslock._read_pid(path) == os.getpid(),
          "заброшенный замок перехвачен и записан заново (не «владеем пустотой»)")
check(bump("lock_abandoned_reclaimed") - before >= 1, "метрика lock_abandoned_reclaimed выросла")

# ------------------------------------------------------------------ 8. таймаут = данные целы
say("\n=== 8. ТАЙМАУТ ЗАПИСИ: файл НЕ тронут, сигнал не помечен обработанным ===")
config.TARGETS_DIR = TARGETS_DIR
precreate("TIMEOUT")
targets.add_levels("TIMEOUT", [(150.0, targets.GREEN, 20260101, 20991231, "t-1")])
fp = targets._path("TIMEOUT")
with open(fp, encoding="utf-8") as f:
    before_bytes = f.read()
release = threading.Event()


def holder():
    with fslock.FileLock("targets"):
        release.wait(10)


th = threading.Thread(target=holder)
th.start()
time.sleep(0.2)
old_timeout, config.LOCK_TIMEOUT = config.LOCK_TIMEOUT, 0.5
try:
    try:
        targets.apply_price_rules("TIMEOUT", 200.0, "long")
        check(False, "запись должна была упасть с LockTimeout")
    except fslock.LockTimeout:
        check(True, "поток этого же процесса не дал записать — LockTimeout")
finally:
    config.LOCK_TIMEOUT = old_timeout
    release.set()
    th.join()
with open(fp, encoding="utf-8") as f:
    check(f.read() == before_bytes, "байты файла ровно те же — ничего не дописано и не испорчено")
rules = targets.apply_price_rules("TIMEOUT", 200.0, "long")
check(rules["closed"] == [150.0] and rules["stops"],
      "после освобождения та же операция прошла: данные не потеряны, а отложены")

# ------------------------------------------------------------------ 9. окончания строк
say("\n=== 9. ОКОНЧАНИЯ СТРОК: правка не превращает LF в CRLF (problems.md §1.7) ===")
config.TARGETS_DIR = TARGETS_DIR
precreate("EOLT")
fp = targets._path("EOLT")
with open(fp, encoding="utf-8", newline="") as f:
    raw = f.read()
with open(fp, "w", encoding="utf-8", newline="\n") as f:
    f.write(raw.replace("\r\n", "\n"))
targets.add_levels("EOLT", [(77.0, targets.RED, 20260101, 20991231, "eol-1")])
with open(fp, encoding="utf-8", newline="") as f:
    check("\r" not in f.read(), "LF-файл остался LF после правки")
targets.apply_price_rules("EOLT", 20.0, "long")
with open(fp, encoding="utf-8", newline="") as f:
    check("\r" not in f.read(), "LF-файл остался LF и после реакции на цену")
lines, _eol = targets._read_lines(fp)
targets._write_lines(fp, lines, "\r\n")          # переделываем файл в CRLF
targets.add_levels("EOLT", [(78.0, targets.RED, 20260101, 20991231, "eol-2")])
with open(fp, encoding="utf-8", newline="") as f:
    raw = f.read()
check("\r\n" in raw and "\r\r" not in raw, "CRLF-файл остался CRLF (и без двойных CR)")

# ------------------------------------------------------------------ 10. working.Locked
say("\n=== 10. working.Locked — тот же примитив, тот же путь замка ===")
check(issubclass(working.Locked, fslock.FileLock), "Locked построен на fslock.FileLock")
check(issubclass(fslock.LockTimeout, TimeoutError),
      "LockTimeout — подкласс TimeoutError (старые `except TimeoutError` работают)")
path = config.LOCK_FILE
t0 = time.time()
with working.Locked():
    check(os.path.exists(path) and fslock._read_pid(path) == os.getpid(),
          "working.json.lock создаётся в корне и содержит наш PID")
    with working.Locked():
        pass
check(time.time() - t0 < 2.0, f"вложенный Locked не ждал себя ({time.time() - t0:.2f}с)")
check(not os.path.exists(path), "после блока working.json.lock снят")
write_lock(path, str(dead_pid()))
with working.Locked(timeout=10):
    check(True, "мёртвый working.json.lock очищается тем же кодом")

# ------------------------------------------------------------------ итог
say("\n--- метрики замка ---")
for name in ("lock_acquires", "lock_waits", "lock_stale_cleaned", "lock_own_pid_reclaimed",
             "lock_abandoned_reclaimed", "lock_unreadable_wait", "lock_thread_timeouts",
             "target_replace_retries", "target_replace_retries_exhausted",
             "target_read_retries", "target_read_retries_exhausted"):
    say(f"  {name}: {metrics.get(name, 0)}")
shutil.rmtree(WORK, ignore_errors=True)
say(f"\nвременный каталог удалён: {WORK}")
if FAILED:
    say(f"\n✗ ПРОВАЛЕНО ПРОВЕРОК: {len(FAILED)}")
    for msg in FAILED:
        say(f"   - {msg}")
    sys.exit(1)
say("\n✓ все проверки зелёные")
