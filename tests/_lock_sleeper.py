"""Живой процесс-владелец замка для test_targets_lock.py: печатает свой PID и спит.

Нужен, чтобы проверить: замок с PID ЖИВОГО процесса сносить нельзя — его дожидаются.
"""
import os
import sys
import time

print(os.getpid(), flush=True)
time.sleep(float(sys.argv[1]) if len(sys.argv) > 1 else 30.0)
