# AGENTS.md

## 🔴 НИЧЕГО НЕ КОММИТИТЬ БЕЗ РАЗРЕШЕНИЯ 🔴

## 🔴 НЕ ОБРЕЗАТЬ СООБЩЕНИЯ 🔴
Никогда не обрезать текст `[:200]`, `[:100]`, `truncate` — всегда показывать полностью.

## 🔴 НЕ ЗАПУСКАТЬ get_moex_data.py ПАРАЛЛЕЛЬНО 🔴
- Параллельные запросы → **бан MOEX на 1 минуту**
- Цены запускать **последовательно, в цикле с паузой 5 секунд**:
  ```powershell
  $env:PYTHONIOENCODING='utf-8'; foreach ($t in @('RTKM','ASTR')) { python get_moex_data.py $t; Start-Sleep -Seconds 5 }
  ```
- При таймауте/бане — подождать и повторить тем же способом

## Основные скилы (`.opencode/skills/`)
| Скил | Триггеры | Что делает |
|------|---------|-----------|
| `signal-processing` | любой тикер, «проверь X», «check X» | цена → портфель → таргет/стоп → плашка → TARGETS |
| `telegram-poller` | «запусти анализ» | get_messages.py → фото→LM → тикеры→signal-processing |
| `chat-export` | «проанализируй ПУТЬ», «посмотри ПУТЬ» | result.json → фото→LM → тикеры→signal-processing |
| `bond-check` | «облигаци», «bond», «купон» | ISIN, bond_coupons.py, стоп-обработка |
| `targets-manager` | (вызывается из signal-processing) | TARGETS файлы: 10-лимит, дедупликация, защита от Write |

## Команды
```powershell
$env:PYTHONIOENCODING='utf-8'; python get_messages.py           # 1 сообщение из Telegram
python get_moex_data.py TICKER                                   # цена (5 fallback-источников)
python analyze_attachments.py FILE_ID [caption]                  # анализ фото/PDF из TG
python check_signal.py "НАЗВАНИЕ_ИЛИ_ТИКЕР"                      # проверка сигнала
python bond_coupons.py --week/month/--next-month/--bond "NAME"  # купоны
python analyze_chat_export.py "ПУТЬ"                             # анализ экспорта чата
```

## Инфраструктура
- MOEX ISS → только через SOCKS5 (`PROXY` в `.env`)
- LM Studio: `http://192.168.2.107:1234/v1/chat/completions`, модель `qwen/qwen3.6-35b-a3b`
- Изображения >800px → краш, запасная модель: `qwen3.5-9b-uncensored`
- Telegram: PROXY первым (15s), direct fallback (5s). MARK_READ=1 — авто-прочтение.
- Всегда `$env:PYTHONIOENCODING='utf-8'`
- `.gitattributes`: CRLF для `*.lua *.py *.txt *.md *.json`

## 🔴 ПОРЯДОК В chat-export: ОБЛИГАЦИИ ПЕРВЫМИ 🔴
При обработке экспорта чата Telegram (skill `chat-export`):
1. Сначала **ОБЯЗАТЕЛЬНО** сканировать ВСЕ сообщения на облигации (`облигация`, `bond`, `купон`, `ОФЗ`, `флоатер`)
2. Если найдены → **bond-check** (ISIN → `bond_coupons.py`)
3. И только потом — signal-processing для акций
4. **НЕ ПРОПУСКАТЬ** bond-check из-за того, что сообщение «выглядит как обзор» — это НЕ повод

## 🔴 BOND-CHECK: ПОСШАГОВАЯ ПРОЦЕДУРА 🔴
Когда в сообщении найдена облигация — ВЫПОЛНЯТЬ КАЖДЫЙ ШАГ ПОСЛЕДОВАТЕЛЬНО, БЕЗ ПРОПУСКОВ:
1. **Извлечь ISIN** из текста сообщения. Если ISIN нет в тексте → `websearch "{название} ISIN облигация"` → найти ISIN
2. **Запустить** `python bond_coupons.py --bond "NAME"` или `--week`/`--month`
3. **Вывести список** всех найденных облигаций с ISIN и купонами пользователю
4. **НЕ СОКРАЩАТЬ** процедуру. НЕ пропускать шаги. НЕ пытаться быть «эффективным».
   Если скрипт вернул «не найдена» — это НЕ причина пропустить вывод списка. Пользователь должен видеть ВСЕ облигации, даже если их нет в портфеле.

## Поиск тикера
Если неизвестен: `websearch "{company} MOEX ticker"` → `python moex/get_data_proxy.py GUESS` → добавить в `INSTRUMENT_MAP`

## Ключевые файлы
| Файл | Назначение |
|------|-----------|
| `instruments.py` | INSTRUMENT_MAP (85+ тикеров), in_portfolio() |
| `broker.txt` | Портфель (tab: №, name, type, %) |
| `bonds.txt` | Портфель облигаций (таб: №, name, %, type, position) |
| `.env` | BOT_TOKEN, TG_API_ID/HASH, PROXY, MARK_READ (gitignored) |
| `price_cache/` | Кэш цен, TTL 1 день |
| `temp/` | Временные файлы (кэш MOEX, bond_map) |
| `attachments/` | Кэш анализа фото/PDF |
| `TARGETS/` | TARGET_<TICKER>.lua с целевыми уровнями |

## Новые тикеры
| Тикер | Название | Когда добавлен |
|-------|---------|---------------|
| `LENT` | Лента | 2026-06-04 |
| `WUSH` | ВУШ Холднг | 2026-06-05 |
| `LSRG` | Группа ЛСР | 2026-06-04 |
| `FLOT` | Совкомфлот | 2026-07-02 |
| `AQUA` | Инарктика | 2026-07-02 |
| `APRI` | АПРИ | 2026-07-15 |
