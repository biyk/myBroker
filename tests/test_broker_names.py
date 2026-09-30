r"""Регресс на счётчик портфеля: load_broker_tickers() не должен считать строкой портфеля заголовок.

История: проверка `line.startswith("\tИнструмент")` стояла ПОСЛЕ `line.strip()`, то есть не
срабатывала никогда, и из заголовка «\tИнструмент\tВид\t% активов» в множество имён падало
«вид». Любое число «позиций портфеля» в документах было завышено на единицу, а
in_portfolio() считал бумагу с именем «Вид» лежащей в портфеле.
"""
import io
import os
import sys
import tempfile

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)
sys.path.insert(0, ROOT)

from lib.instruments import INSTRUMENT_MAP, in_portfolio, load_broker_tickers  # noqa: E402

fails = []


def check(name, got, want):
    if got != want:
        fails.append(f"{name}: получено {got!r}, ожидалось {want!r}")
        print(f"✗ {name}: {got!r} != {want!r}")
    else:
        print(f"✓ {name}: {got!r}")


# 1) боевой файл: 71 позиция, заголовка в именах нет
names = load_broker_tickers("broker.txt")
check("broker.txt позиций", len(names), 71)
check("«вид» не попал в имена", "вид" in names, False)
check("«инструмент» не попал в имена", "инструмент" in names, False)
check("живое имя на месте", "сбербанк" in names, True)
check("преф не слился с обычкой в имени", "сбербанк-п" in names, True)

# 2) bonds.txt — тот же формат с заголовком: 178 позиций
bonds = load_broker_tickers("bonds.txt")
check("bonds.txt позиций", len(bonds), 178)
check("в bonds заголовок не позицией", "вид" in bonds or "позиция" in bonds, False)

# 3) in_portfolio по доказанному имени, и мимо — по фантазийному
check("in_portfolio(SBER)", in_portfolio("SBER"), True)
check("в боевом множество нет «вид»", "вид" in load_broker_tickers(), False)
check("in_portfolio(нет в карте)", in_portfolio("ZZZZ"), False)

# 4) синтетический файл: строки без числового индекса не считаются позициями
tmp = os.path.join(tempfile.gettempdir(), "broker_shapes.txt")
with open(tmp, "w", encoding="utf-8", newline="") as f:
    f.write("\tИнструмент\tВид\t% активов\n"      # заголовок
            "1\tСбербанк\tА\t1,11\n"              # позиция
            "комментарий без колонок\n"           # мусор
            "\t\t\n"                             # пустая с табами
            "X\tГазпром\tА\t0,5\n")               # не-числовой индекс = не позиция
check("формы строк: только валидные позиции", sorted(load_broker_tickers(tmp)),
      ["сбербанк"])
os.remove(tmp)

# 5) карта тикеров не потеряна (этот тест ещё и про то, что импорт не сломан)
check("INSTRUMENT_MAP записей", len(INSTRUMENT_MAP), 81)

print("\nОШИБОК:", len(fails))
for f_ in fails:
    print("  ", f_)
sys.exit(1 if fails else 0)
