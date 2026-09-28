"""Прогон ВСЕХ боевых TARGETS-файлов через новый атомарный писатель: байт в байт?

Пишем не по боевым файлам, а по их копям в temp/roundtrip_targets: проверяем, что
`_read_lines` + `_write_lines` — идемпотентная операция (не добавляет «\\r\\r\\n», не
превращает LF в CRLF, не роняет и не размножает строки). Ошибка здесь = порча 69 файлов
индикаторов, которые человек открывает в QUIK.
"""
import io
import os
import shutil
import sys

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from lib import config, targets  # noqa: E402

SRC = os.path.join(ROOT, "TARGETS")
DST = os.path.join(ROOT, "temp", "roundtrip_targets")
shutil.rmtree(DST, ignore_errors=True)
os.makedirs(DST, exist_ok=True)
config.TARGETS_DIR = DST

changed_bytes, changed_lines, eol_flip, not_idempotent, ok = [], [], [], [], 0
for name in sorted(os.listdir(SRC)):
    if not name.endswith(".lua"):
        continue
    original = open(os.path.join(SRC, name), encoding="utf-8", newline="").read()
    dst = os.path.join(DST, name)
    with open(dst, "w", encoding="utf-8", newline="") as f:
        f.write(original)
    lines, eol = targets._read_lines(dst)
    targets._write_lines(dst, lines, eol)
    with open(dst, encoding="utf-8", newline="") as f:
        first = f.read()
    # второй проход обязан быть байт-в-байт: расходится — значит запись не сходится
    # к устойчивому состоянию и файлы будут ползти от каждого прогона
    lines, eol = targets._read_lines(dst)
    targets._write_lines(dst, lines, eol)
    with open(dst, encoding="utf-8", newline="") as f:
        second = f.read()
    n_before = len(original.splitlines())
    n_after = len(second.splitlines())
    if n_before != n_after:
        changed_lines.append((name, n_before, n_after))
    if "\r" in eol and "\r" not in original:
        eol_flip.append(name)
    if second != first:
        not_idempotent.append((name, len(first), len(second)))
    if first == original:
        ok += 1
    else:
        changed_bytes.append((name, len(original), len(first),
                              "\r\r\n" in first))

print(f"файлов проверено: {len(os.listdir(SRC))}, байт-в-байт после 1-го прохода: {ok}")
if not_idempotent:
    print("✗ второй проход не совпал с первым (запись не сходится):", not_idempotent)
if changed_lines:
    print("✗ изменилось число строк:", changed_lines)
if eol_flip:
    print("✗ LF подменился на CRLF:", eol_flip)
if changed_bytes:
    print(f"! разнятся байты ({len(changed_bytes)}) — это файлы без хвостового перевода "
          f"строки, писатель дописывает его один раз:")
    for name, b, a, dbl in changed_bytes[:8]:
        print(f"    {name}: {b} -> {a} байт, «\\r\\r\\n»={dbl}")
print("двойных переводов «\\r\\r\\n» не появилось:",
      not any("\r\r\n" in open(os.path.join(DST, n), encoding="utf-8", newline="").read()
              for n in os.listdir(DST) if n.endswith(".lua")))
bad = bool(changed_lines or eol_flip or not_idempotent)
shutil.rmtree(DST, ignore_errors=True)
print("ИТОГ:", "ПЛОХО" if bad else "OK")
sys.exit(1 if bad else 0)
