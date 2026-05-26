# Формат вывода инструментов

При парсинге сообщений от @biyk_im используй следующий формат для каждого инструмента:

```
==================================================
  Инструмент: Название (ТИКЕР)
  Таргет: 750₽
  Дата: 2027-03-10
  СтопЛосс: 542.3₽
  Текущая цена: 602.6₽
==================================================
```

## Правила

- **Таргет** — цена, указанная в сообщении (целевая цена)
- **Дата** — +1 год от даты оригинального сообщения (из `forward_date` или `date`)
- **СтопЛосс** — 90% от текущей цены (полученной через MOEX ISS API)
- **Текущая цена** — запрашивается через `iss.moex.com` по тикеру
- Если инструмент не найден в `INSTRUMENT_MAP` — пропустить
- Если MOEX не отвечает — вывести `N/A`

## MOEX ISS API

Получение данных по тикеру:

```bash
$env:PYTHONIOENCODING='utf-8'; python get_moex_data.py ТИКЕР
```

Эндпоинты:

| Данные | URL |
|--------|-----|
| Текущая цена | `iss.moex.com/iss/engines/stock/markets/shares/securities/{TICKER}.json?iss.meta=off&iss.only=marketdata&marketdata.columns=SECID,BOARDID,LAST` |
| Листинг (дата начала торгов) | `iss.moex.com/iss/securities/{TICKER}.json?iss.meta=off&iss.only=boards&boards.columns=boardid,listed_from,history_from,is_primary` |

- **Текущая цена** — `LAST` из `marketdata` для доски `TQBR`
- **Листинг** — `listed_from` для доски `TQBR` (основной режим), `earliest` — минимальная дата по всем доскам

## Команда запуска

При сообщении в чате **"запусти анализ"** выполнить:

```bash
$env:PYTHONIOENCODING='utf-8'; python get_messages.py
```

Затем проанализировать вывод и дать ответ пользователю согласно формату выше.
