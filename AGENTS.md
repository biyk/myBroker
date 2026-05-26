# AGENTS.md

## No commit without permission

## Architecture

Telegram bot that receives forwarded trade signals (`@biyk_im`), extracts ticker/price/stop/date, checks portfolio (`broker.txt`), fetches current MOEX price, and outputs formatted analysis.

## Command to fetch new messages

```powershell
$env:PYTHONIOENCODING='utf-8'; python get_messages.py
```

## Analysis order (per signal)

0. **Bond check** — if message text mentions «облигация» or «облигации» → print specific bond tickers/ISINs (e.g. `SU26235RMFS0`) mentioned in the message text, stop
1. **Digest handling** — never skip digest/news messages; extract each ticker mentioned and process per rules below
2. **Portfolio check** — `instruments.py`: `in_portfolio(ticker)` checks BOTH `INSTRUMENT_MAP` (ticker → name) AND broker.txt (name must exist). Always use `in_portfolio()` function, not just check instruments.py

## Reminder
- Ticker in INSTRUMENT_MAP ≠ in portfolio. Must also exist in broker.txt
- Use `instruments.py` in_portfolio() to verify, it does both checks
- For each analyzed ticker: also update TARGETS/TARGET_<TICKER>.lua with target and stop-loss lines (create from TARGET_SBER.lua if not exists, but remove old lines first — only add current target and stop-loss)
- Max 10 lines in TARGETS files — warn if exceeded
3. If **not in portfolio** → `ОТСУТСТВУЕТ В ПОРТФЕЛЕ`, stop
4. If **in portfolio** → get current price via `get_moex_data.py TICKER`
5. Compute target: from message if specified; else if message mentions an upside % (e.g. «+12%», «апсайд 12%») → target = current_price × (1 + upside%/100) for long, target = current_price × (1 − upside%/100) for short
6. Compute stop-loss (from message, or 90% of current price)
7. Compute target date (forward_date + срок идеи, or +1 year)
8. If date < today → `ИДЕЯ ПРОСРОЧЕНА!` + status icon `(✓)` / `(✗)` / `(?)`

## Output format

```
==================================================
  Инструмент: Название (ТИКЕР)
  Таргет: 750₽
  Дата: 2027-03-10
  СтопЛосс: 542.3₽
  Текущая цена: 602.6₽
==================================================
```

- For short ideas: target < price, stop > price. Status icons work the same.

## MOEX price fetching

`get_moex_data.py TICKER` — coordinator trying sources in order:

| Source | Method |
|--------|--------|
| `moex/get_data_direct.py` | curl, no proxy (fails — direct timeout) |
| `moex/get_data_proxy.py` | curl + socks5 **← usually works** |
| `moex/get_data_requests.py` | Python requests, no proxy (timeout) |
| `moex/get_data_requests_proxy.py` | Python requests + socks5 (SSL issues) |
| `moex/get_data_yahoo.py` | Yahoo Finance (stale RF data) |

**MOEX ISS is only reachable via SOCKS5 proxy** (`192.168.2.136:1080` from `.env`).

## Key files

| File | Purpose |
|------|---------|
| `instruments.py` | `INSTRUMENT_MAP` (MOEX ticker → broker.txt name), `in_portfolio()` |
| `broker.txt` | Portfolio holdings (tab-separated: №, name, type, % assets) |
| `get_messages.py` | Fetches forwarded messages; respects `MARK_READ` env var |
| `get_moex_data.py` | MOEX price coordinator with 5-source fallback chain |
| `analyze_attachments.py` | Sends photo/PDF to LM Studio (`qwen/qwen3.6-35b-a3b`) for description |
| `.env` | BOT_TOKEN, PROXY, MARK_READ (gitignored) |
| `attachments/` | Cached LM Studio descriptions by file_unique_id (gitignored)
| `TARGETS/` | Target/stop lines per ticker (TARGET_<TICKER>.lua) |

## Tips

- Unknown ticker? Search web for `"{company_name} MOEX ticker"`, then try via `get_moex_data.py TICKER`
- To find a ticker quickly: try guesses through `python moex/get_data_proxy.py GUESS`
- Run with `$env:PYTHONIOENCODING='utf-8'` prefix on every Python command
- Forward date = `forward_date` or `date` field in JSON; срок идеи ranges use the max (e.g. "3-4 недели" = 4 weeks)
- "горизонте 12 месяцев" in text = +12 months
- For each analyzed ticker: update TARGETS/TARGET_<TICKER>.lua (create from TARGET_SBER.lua if not exists, remove old lines first, only add current target and stop-loss; if line already exists with same level, skip adding)
- Max 10 lines in TARGETS files — warn if exceeded
