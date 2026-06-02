# AGENTS.md

## No commit without permission

## ЖЁСТКОЕ ПРАВИЛО: после «запусти анализ» / «анализ» — полный автомат, без вопросов

1. Запустить `get_messages.py` (1 сообщение за запуск)
2. Если в сообщении есть `photo` или `document` (любого типа) — сначала `analyze_attachments.py FILE_ID [caption]`
3. Извлечь все тикеры из caption/text И из результата анализа attachment
4. Для КАЖДОГО тикера: цена → плашка → TARGETS. Не спрашивать.

## Команды

```powershell
# Получить 1 следующее сообщение
$env:PYTHONIOENCODING='utf-8'; python get_messages.py

# Цена с fallback-цепочкой (5 источников)
python get_moex_data.py TICKER

# Анализ изображения (кэшируется в attachments/<file_unique_id>.json)
python analyze_attachments.py FILE_ID [caption]

# Проверка сигнала по имени/тикеру
python check_signal.py "НАЗВАНИЕ_ИЛИ_ТИКЕР"
```

Всегда использовать префикс `$env:PYTHONIOENCODING='utf-8'`.

## Инфраструктура

- MOEX ISS доступен только через SOCKS5 `192.168.2.136:1080` (из `.env` PROXY).
- `get_moex_data.py` падает через 5 источников: direct → proxy → requests → requests+proxy → Yahoo.
- LM Studio: `http://192.168.2.107:1234/v1/chat/completions`, модель `qwen/qwen3.6-35b-a3b`.
  - Изображения >800px → crash (Exit code 18446744072635812000). Запасная модель: `qwen3.5-9b-uncensored`.
- Telegram API: `get_messages.py` пробует PROXY → direct, первый успешный.

## Анализ сигнала (порядок)

1. **Bond check**: если в тексте «облигация»/«облигации» → вывести ISIN из текста, stop.
2. **Digest**: не пропускать — извлечь каждый упомянутый тикер и обработать.
3. **Цена**: `get_moex_data.py TICKER` для всех тикеров.
4. **Портфель**: `instruments.in_portfolio(ticker)` — проверяет И `INSTRUMENT_MAP` (тикер→название), И `broker.txt` (название найдено). Информационно, не блокирует.
5. **Таргет**: из сообщения; если указан % апсайда → `price × (1 ± upside%/100)` (long +, short −).
6. **Стоп-лосс**: из сообщения, иначе 90% от текущей цены.
7. **Дата**: forward_date + срок идеи (макс из диапазона), иначе +1 год.
8. **Просрочка**: если дата < today → `ИДЕЯ ПРОСРОЧЕНА!` + иконка `(✓)/(✗)/(?)`.
9. **date_start**: forward_date в YYYYMMDD. Если == сегодня → минус 1 день (вчера).
10. **Плашка** для каждого тикера:
    ```
    ==================================================
      Инструмент: Название (ТИКЕР)
      Таргет: XXX₽
      Дата: YYYY-MM-DD
      СтопЛосс: XXX₽
      Текущая цена: XXX₽
      Статус: В ПОРТФЕЛЕ ✓ / ОТСУТСТВУЕТ В ПОРТФЕЛЕ (?) / (✗)
    ==================================================
    ```
11. **TARGETS/TARGET\_<TICKER>.lua**: ADD новые линии (сохранять ВСЕ существующие). Long: target зелёный (0,200,0), stop красный (255,0,0). Short: наоборот.
    - Если level уже есть — skip.
    - **10-лимит**: если добавление превысит 10 → удалить min level и max level, затем добавить. Не останавливаться.
    - Шаблон: `TARGET_SBER.lua`.

## CRLF (для Notepad)

`.gitattributes` форсирует CRLF для `*.lua *.py *.txt *.md *.json`. Не менять.

## Ключевые файлы

| Файл | Назначение |
|------|-----------|
| `instruments.py` | `INSTRUMENT_MAP` (85+ тикеров), `in_portfolio()` |
| `broker.txt` | Портфель (tab: №, name, type, %). Header: `\tИнструмент\tВид\t% активов` |
| `get_messages.py` | Получение одного сообщения; `MARK_READ=1` в `.env` для авто-прочтения |
| `get_moex_data.py` | Координатор цен (5 fallback-источников) |
| `analyze_attachments.py` | Анализ фото/PDF через LM Studio. Кэш в `attachments/` |
| `.env` | `BOT_TOKEN`, `PROXY`, `MARK_READ` (gitignored) |
| `check_signal.py` | Проверка сигнала: цена vs TARGET линии. Если ниже красного → продать, если выше зелёного → удалить и добавить красный на 90% |
| `TARGETS/` | `TARGET_<TICKER>.lua` с целевыми уровнями |

## Поиск тикера

Если неизвестен: `websearch "{company_name} MOEX ticker"` → проверить через `python moex/get_data_proxy.py GUESS` → если найден, добавить в `INSTRUMENT_MAP`.

## Парсинг дат

- `forward_date` из JSON сообщения (Unix timestamp).
- «3-4 недели» → 4 недели. «горизонте 12 месяцев» → +12 мес.
