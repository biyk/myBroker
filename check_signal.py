import sys
import os
import re
import subprocess


sys.stdout.reconfigure(encoding='utf-8', errors='replace')

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from instruments import INSTRUMENT_MAP

TARGETS_DIR = "TARGETS"
GREEN = (0, 200, 0)
RED = (255, 0, 0)
MAX_LINES = 10

def find_ticker(name):
    import difflib
    name_clean = name.strip().lower().replace(" ", "").replace("-", "").replace("_", "").replace(".", "")
    for ticker, iname in INSTRUMENT_MAP.items():
        iname_clean = iname.lower().replace(" ", "").replace("-", "").replace("_", "").replace(".", "")
        if iname_clean == name_clean:
            return ticker
    upper = name.strip().upper()
    if upper in INSTRUMENT_MAP:
        return upper
    # fuzzy match
    best_ticker, best_ratio = None, 0.0
    for ticker, iname in INSTRUMENT_MAP.items():
        iname_clean = iname.lower().replace(" ", "").replace("-", "").replace("_", "")
        ratio = max(
            difflib.SequenceMatcher(None, name_clean, iname_clean).ratio(),
            difflib.SequenceMatcher(None, name_clean, iname_clean[:5]).ratio() if len(iname_clean) > 5 else 0
        )
        if ratio > best_ratio:
            best_ratio = ratio
            best_ticker = ticker
    if best_ratio >= 0.5:
        return best_ticker
    return None

def fetch_price(ticker):
    result = subprocess.run(
        [sys.executable, "get_moex_data.py", ticker],
        capture_output=True, text=False, timeout=120
    )
    stdout = result.stdout.decode("utf-8", errors="replace")
    for line in stdout.split("\n"):
        if "Текущая цена:" in line:
            val = line.split(":")[-1].strip().replace("₽", "").replace(",", ".").strip()
            try:
                return float(val)
            except ValueError:
                return None
    return None

def parse_levels(content):
    pattern = re.compile(
        r"\{\s*level\s*=\s*([\d.]+)\s*,\s*color\s*=\s*RGB\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*\)",
        re.IGNORECASE
    )
    levels = []
    for m in pattern.finditer(content):
        levels.append({
            "level": float(m.group(1)),
            "r": int(m.group(2)),
            "g": int(m.group(3)),
            "b": int(m.group(4)),
            "match": m.group(0),
            "start": m.start(),
            "end": m.end(),
        })
    return levels

def is_green(c):
    return (c["r"], c["g"], c["b"]) == GREEN

def is_red(c):
    return (c["r"], c["g"], c["b"]) == RED

def build_new_line(level, color, date_start="", date_end=""):
    r, g, b = color
    parts = [f"    {{ level = {level}, color = RGB({r}, {g}, {b})"]
    if date_start:
        parts[0] += f", date_start = {date_start}"
    if date_end:
        parts[0] += f", date_end = {date_end}"
    parts[0] += " },"
    return parts[0]

def run():
    if len(sys.argv) < 2:
        print("Usage: python check_signal.py <НАЗВАНИЕ_ИЛИ_ТИКЕР>")
        sys.exit(1)

    query = sys.argv[1]
    ticker = find_ticker(query)

    if not ticker:
        print(f"Тикер не найден для: {query}")
        sys.exit(1)

    name = INSTRUMENT_MAP.get(ticker, ticker)
    print(f"Инструмент: {name} ({ticker})")

    price = fetch_price(ticker)
    if price is None:
        print("Не удалось получить цену")
        sys.exit(1)
    print(f"Текущая цена: {price}₽")

    target_file = os.path.join(TARGETS_DIR, f"TARGET_{ticker}.lua")
    if not os.path.exists(target_file):
        print(f"TARGET-файл не найден: {target_file}")
        sys.exit(0)

    with open(target_file, encoding="utf-8") as f:
        content = f.read()

    levels = parse_levels(content)
    if not levels:
        print("Уровни не найдены в TARGET-файле")
        sys.exit(0)

    green_levels = [l for l in levels if is_green(l)]
    red_levels = [l for l in levels if is_red(l)]

    triggered_green = [l for l in green_levels if price > l["level"]]
    triggered_red = [l for l in red_levels if price < l["level"]]

    modified = False

    # Check sell signal
    if triggered_red:
        for l in triggered_red:
            print(f"⚠️  Цена ({price}) ниже красного уровня {l['level']}!")
        print("🚨 СРОЧНО ПРОДАТЬ!")

    # Check green lines hit
    if triggered_green:
        print(f"\nЦена превысила {len(triggered_green)} зелёных уровней:")
        for l in triggered_green:
            print(f"  + Уровень {l['level']} достигнут, удаляю...")

        # Re-read file content for safe line-by-line removal
        with open(target_file, encoding="utf-8") as f:
            lines = f.readlines()

        # Identify line numbers to remove (full line containing the match)
        remove_indices = set()
        for tg in triggered_green:
            for i, line in enumerate(lines):
                if tg["match"] in line and i not in remove_indices:
                    remove_indices.add(i)
                    break

        # Remove lines (reverse order)
        for i in sorted(remove_indices, reverse=True):
            del lines[i]

        # Now count remaining levels in the file
        remaining_content = "".join(lines)
        remaining_levels = parse_levels(remaining_content)
        remaining_count = len(remaining_levels)

        # Add new red line at 90% of current price for each removed green
        new_stop = round(price * 0.9, 2)
        new_lines_to_add = len(triggered_green)

        import datetime
        today = datetime.date.today()
        date_start = (today - datetime.timedelta(1)).strftime("%Y%m%d")  # yesterday
        date_end = (today + datetime.timedelta(365)).strftime("%Y%m%d")  # +1 year

        # Check 10-limit
        projected = remaining_count + new_lines_to_add
        if projected > MAX_LINES:
            # Need to remove min and max levels first
            all_levels_sorted = sorted(remaining_levels, key=lambda x: x["level"])
            min_level = all_levels_sorted[0]["level"]
            max_level = all_levels_sorted[-1]["level"]

            # Remove lines containing min and max
            remove_extra = set()
            for i, line in enumerate(lines):
                for l in remaining_levels:
                    if l["level"] == min_level and l["match"] in line:
                        remove_extra.add(i)
                        break
                for l in remaining_levels:
                    if l["level"] == max_level and l["match"] in line:
                        remove_extra.add(i)
                        break

            for i in sorted(remove_extra, reverse=True):
                del lines[i]

            print(f"  Превышен лимит {MAX_LINES}: удалён min ({min_level}) и max ({max_level})")

        # Insert new red lines before the closing `}`
        # Find the Levels closing brace line
        insert_pos = None
        for i, line in enumerate(lines):
            if line.strip() == "}":
                insert_pos = i
                break

        if insert_pos is not None:
            for _ in range(new_lines_to_add):
                new_line = build_new_line(new_stop, RED, date_start, date_end) + "\n"
                lines.insert(insert_pos, new_line)

        content = "".join(lines)
        modified = True
        print(f"  Добавлен красный уровень: {new_stop} (90% от {price})")

    if modified:
        with open(target_file, "w", encoding="utf-8") as f:
            f.write(content)
        print(f"\nФайл {target_file} обновлён")
    else:
        print("Изменений не требуется")

if __name__ == "__main__":
    run()
