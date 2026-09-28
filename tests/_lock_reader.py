"""Дочерний читатель для test_targets_lock.py: долбит разбором один TARGETS-файл.

Нужен, чтобы проверить гипотезу Windows: открытая на чтение ручка ломает чужой
os.replace (PermissionError), и наоборот. Читатель не должен ни падать, ни видеть
полураспавшийся файл.
Аргументы: <каталог TARGETS> <тикер> <сколько секунд читать> <каталог замка>.
"""
import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from lib import config, targets  # noqa: E402

config.TARGETS_DIR = sys.argv[1]
ticker = sys.argv[2]
seconds = float(sys.argv[3])
config.TEMP_DIR = sys.argv[4]

errors, empty_reads, sizes = [], [], []
reads = 0
deadline = time.time() + seconds
while time.time() < deadline:
    i = reads
    reads += 1
    try:
        lv = targets.levels(ticker)
        sizes.append(len(lv))
        if not lv:
            empty_reads.append(i)
    except Exception as e:
        errors.append(f"{i}: {type(e).__name__}: {e}")

print(json.dumps({"pid": os.getpid(), "reads": reads, "errors": errors[:5],
                  "min_levels": min(sizes) if sizes else 0,
                  "max_levels": max(sizes) if sizes else 0,
                  "empty_reads": empty_reads[:5]}))
