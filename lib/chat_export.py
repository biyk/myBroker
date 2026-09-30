"""Разбор ручного экспорта чата Telegram (папка с result.json) — «сырьё» для оператора.

Модуль печатает сводку по сообщениям, достаёт кандидатов в тикеры ($TICKER, #ХЕШТЕГ)
и распознаёт вложения. Автономный прогон того же экспорта — `python pipeline.py`
(он читает export/result.json сам через lib/sources.py); этот модуль — ручной проход,
чтобы посмотреть содержимое глазами и принять решение.

Распознавание фото/PDF здесь НЕ дублирует зрение, а делегируется
lib/attachments.parse_attachment — оттуда:
  • текстовый слой PDF (читаем знаками, LM не трогаем вовсе);
  • ужатие картинок до IMG_MAX_DIM (старый код слал base64 как есть — краш LM >800px);
  • рабочий адрес LM Studio и модели из config (был захардкожен мёртвый 192.168.2.107);
  • общий кэш attachments/<имя файла>.json — тот же ключ, что у пайплайна, поэтому
    ранее разобранные вложения не перебираются заново.

Запуск:  python -m lib.chat_export "ПУТЬ_К_ПАПКЕ_ЭКСПОРТА"
"""
import json
import os
import re
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# запуск по пути (python lib/chat_export.py) требует корня проекта в sys.path
# (модуль лежит непосредственно в lib/ — один уровень вверх от файла до корня)
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from lib import attachments, llm  # noqa: E402


def extract_text(msg):
    """text экспорта: строка ИЛИ массив строк/объектов {"text": ...} (так разметка) -> одна строка."""
    text = msg.get("text", "")
    if isinstance(text, str):
        return text
    parts = []
    for item in text:
        if isinstance(item, str):
            parts.append(item)
        elif isinstance(item, dict):
            parts.append(item.get("text", ""))
    return "".join(parts)


def extract_tickers(text):
    """Кандидаты в тикеры: $SBER и #ХЕШТЕГ в верхнем регистре длиной до 5 символов.

    Это лишь подсказка глазами: настоящий резолв — за lib/tickers.py в пайплайне."""
    tickers = set()
    for m in re.finditer(r"\$([A-Za-z]+)", text):
        tickers.add(m.group(1))
    for m in re.finditer(r"#(\w+)", text):
        tag = m.group(1)
        if tag.isupper() and len(tag) <= 5:
            tickers.add(tag)
    return tickers


def _attachment_paths(msg, folder):
    """Пути вложений сообщения. Ключи 'photo'/'file' — как читает lib/sources.py."""
    paths = []
    for key in ("photo", "file"):
        val = msg.get(key)
        candidates = val if isinstance(val, list) else [val] if isinstance(val, str) else []
        for v in candidates:
            p = os.path.join(folder, v)
            if os.path.exists(p):
                paths.append(p)
    return paths


def process_export(folder):
    """Обход folder/result.json: печатает сообщения, вложения -> lib/attachments.parse_attachment."""
    jpath = os.path.join(folder, "result.json")
    if not os.path.exists(jpath):
        print(f"Нет {jpath} — указали папку без экспорта?")
        return
    with open(jpath, encoding="utf-8") as f:
        data = json.load(f)

    messages = data.get("messages", [])
    print(f"Всего сообщений: {len(messages)}", flush=True)
    print("=" * 80, flush=True)

    for msg in messages:
        mid = msg.get("id")
        mtype = msg.get("type")
        mdate = msg.get("date", "")
        forwarded = msg.get("forwarded_from", "")
        text = extract_text(msg)
        atts = _attachment_paths(msg, folder)

        print(f"MSG-ID: {mid}")
        print(f"  Type: {mtype}")
        print(f"  Date: {mdate}")
        if forwarded:
            print(f"  Forward: {forwarded}")
        if mtype == "service":
            print(f"  Action: {msg.get('action', '')}")
            print()
            continue

        for att in atts:
            print(f"  Вложение: {os.path.basename(att)}")
            try:
                desc = attachments.parse_attachment(att, text)
                print(f"  [LM]: {desc}")
            except Exception as e:
                print(f"  [LM ошибка]: {type(e).__name__}: {e}")

        if text.strip():
            print(f"  Text: {text}")
            tickers = extract_tickers(text)
            if tickers:
                print(f"  Tickers: {tickers}")

        print(flush=True)


if __name__ == "__main__":
    folder = sys.argv[1] if len(sys.argv) > 1 else "."
    n = llm.ping()
    print(f"LM Studio (зрение): "
          f"{'OK, моделей=' + str(n) if n else 'НЕДОСТУПЕН — вложения без кэша не распознаются'}",
          flush=True)
    process_export(folder)
    print("[LOG] Done", flush=True)
