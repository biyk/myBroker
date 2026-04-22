# AGENTS.md - myBroker Telegram Analyzer

## Quick Start

```bash
# Run analysis
venv\Scripts\python.exe analyze_messages.py

# View stats
venv\Scripts\python.exe stats.py

# Reset processed IDs to re-run from scratch
echo {} > processed_ids.json
```

## Project Structure

- `analyze_messages.py` - Main script: parses Telegram export, sends to LM Studio, saves to DB
- `securities_db.json` - Database with trading ideas (tickers as keys)
- `processed_ids.json` - Set of already-processed message IDs
- `prompts/analyze_message.txt` - Prompt sent to LLM
- `utils/` - Utility scripts (delete_message.py, etc.)
- `.env` - Configuration (TOKEN, CHAT_ID, LIMIT, MODEL)

## Configuration (.env)

```
TG_TOKEN=...
TG_CHAT_ID=-1001397075078
LIMIT=500
MODEL=meta-llama-3.1-8b-instruct
```

## LM Studio

- URL: `http://192.168.2.107:1234`
- Model must be loaded in LM Studio before running
- Default model: `meta-llama-3.1-8b-instruct`

## Database Schema

```json
{
  "TATNP": {
    "идеи": [{"message_id": 2101, "целевая_цена": 750.0, ...}],
    "синонимы": ["Татнефть", "TATNP"]
  }
}
```

## Common Issues

- Char map encoding error on print: data saves correctly, only console output is broken
- Model timeout: check LM Studio is running and model is loaded
- No securities found: often parse error, check debug_response.json

## Files to Ignore

- `venv/`, `ChatExport_2026-04-22/`, `temp/`
- `securities_db.json`, `processed_ids.json` (generated data)