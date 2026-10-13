"""Дочерний писатель для test_targets_lock.py: добавляет N уровней в один TARGETS-файл.

Аргументы: <каталог TARGETS> <базовый уровень> <тикер> <сколько уровней> <каталог замка> [лог]
NO_LOCK=1 в окружении заглушает fslock.FileLock — так тест показывает, что кейс
«lost update» красный именно на отсутствие лока, а не зелёный по случайности.
CHILD_LOCK_TIMEOUT задаёт config.LOCK_TIMEOUT (в тесте короткий, чтобы зависание было
видно, а не молча ждало 120 секунд).
"""
import json
import os
import sys
import time
import faulthandler

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from lib import config, fslock, metrics, targets  # noqa: E402

target_dir, base, ticker, count, lock_dir = sys.argv[1], float(sys.argv[2]), sys.argv[3], \
    int(sys.argv[4]), sys.argv[5]
log_path = sys.argv[6] if len(sys.argv) > 6 else None
config.TARGETS_DIR = target_dir
config.TEMP_DIR = lock_dir
if os.environ.get("CHILD_LOCK_TIMEOUT"):
    config.LOCK_TIMEOUT = float(os.environ["CHILD_LOCK_TIMEOUT"])
if os.environ.get("CHILD_WATCHDOG"):
    # раз в N секунд печатает стек в stderr: видно, завис ли процесс в ожидании замка
    faulthandler.dump_traceback_later(float(os.environ["CHILD_WATCHDOG"]), repeat=True)

if os.environ.get("NO_LOCK") == "1":
    class _NoLock:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *e):
            return False

    fslock.FileLock = _NoLock


def log(msg):
    if log_path:
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(f"{time.time():.3f} pid={os.getpid()} {msg}\n")


added = 0
for i in range(count):
    level = round(base + i * 0.01, 2)
    sid = f"race{int(base)}-{i}"
    t0 = time.time()
    log(f"iter {i} start waits={metrics.get('lock_waits')}")
    rows = targets.add_levels(ticker, [(level, targets.GREEN, 20260101, 20991231, sid)])
    added += len(rows)
    log(f"iter {i} done dt={time.time() - t0:.3f} waits={metrics.get('lock_waits')} "
        f"stale={metrics.get('lock_stale_cleaned')} own={metrics.get('lock_own_pid_reclaimed')} "
        f"acq={metrics.get('lock_acquires')}")

print(json.dumps({"pid": os.getpid(), "base": int(base), "asked": count, "added": added,
                  "waits": metrics.get("lock_waits"), "acquires": metrics.get("lock_acquires"),
                  "stale_cleaned": metrics.get("lock_stale_cleaned"),
                  "own_reclaimed": metrics.get("lock_own_pid_reclaimed"),
                  # Windows-коллизии с читателем: без этой строки «пропавшие уровни»
                  # приходится угадывать — писатель-то завершился с кодом 0
                  "replace_retries": metrics.get("target_replace_retries"),
                  "replace_exhausted": metrics.get("target_replace_retries_exhausted"),
                  "read_retries": metrics.get("target_read_retries"),
                  "read_exhausted": metrics.get("target_read_retries_exhausted")}))
