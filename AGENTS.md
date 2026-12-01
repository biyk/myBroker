# AGENTS.md

Compact operating instructions for agents working in this repo (autonomous Telegram trading pipeline).

## Repo rules
- 🔴 Nothing to commit without explicit user permission.
- 🔴 Never truncate message texts (`[:200]`, `[:100]`, truncate) — always show fully.

## Commands
```powershell
$env:PYTHONIOENCODING='utf-8'; python pipeline.py          # entry: auto (export/ → else Telegram)
python pipeline.py --backend lm                            # text without OmniRouter → LM Studio
python pipeline.py --limit 3 --produce-only              # production-only debug run
python pipeline.py --dry-run --force --ids <msg_id>     # log run only, no data changes
python -m lib.replay blame|runs|show <id>|tail|decisions  # retrospective
python tests/run_offline_suite.py                        # all offline regressions (no network)

Key regressions:
python tests/test_omni_breaker.py      # Omni breaker: open/escalate/mid-probe/stale/cheap-probe
python tests/test_judge_budget.py      # phase budgets (default OFF since 22.10)
python tests/test_judge_gate.py        # judge called only on non-empty extraction
python tests/test_post_judge_gate.py   # post-judge gate (ticker/pct)
python tests/test_stage2_policy.py     # TARGETS policies incl. no-numbers → forecast
```

## Architecture notes (agent traps)
- `pipeline.py` is a thin entry; all logic lives in `lib/`. Flow: source → STAGE1 (Laya/text race → judge → commit) → STAGE2 (resolve → price → TARGETS).
- Text backend: LM Studio only (`TEXT_BACKEND=lm`). Single model `qwen3.6-35b-a3b`; `LM_ATTEMPTS=3`; no fallback chain. `LM_REASONING_EFFORT=none` is required for text (default) — otherwise qwen3.6 dumps all output into `reasoning_content` and truncates before the filled format → `race_no_answer`/no levels. Vision is unaffected by reasoning_effort.
- LM hard constraints: one LM request = hard global budget `LM_TOTAL_BUDGET=900` under `_lm_lock` (serializes vision + text fallback), stream=True with `content`/`reasoning_content` kept separate; queue timeout `LM_QUEUE_TIMEOUT=1800`; `_lm_slot` holds slot only during an attempt; "No models loaded" → `llm.ensure_lm_loaded()` (explicit load API + non-stream warmup, `LM_LOAD_TIMEOUT=240`); after failed vision attempt — mandatory 5s pause before retry.

- Omni breaker (text): window opens after `OMNI_BREAK_AFTER=2` consecutive failures, escalates ×2 per fresh open, cap `OMNI_BREAK_MAX_SEC=1800`. Stale response (started before open) → stale path, level = max(level−1, 0), decided by cheap probe. Mid-open probe rhythm = `min(OMNI_MID_PROBE_SEC, max(2×OMNI_PROBE_TIMEOUT, window//2))`. After window expiry → cheap probe (1 combo, 1 attempt). Already open → leg not raised; degrade via `note_local_fallback` (`race_answered_only_by_local_model`).
- Phase budgets: OFF by default since 22.10 (`JUDGE/AGENT/BONDS/MESSAGE_BUDGET_SEC=0`). Surviving process protection: `LM_TOTAL_BUDGET=900`, `LM_QUEUE_TIMEOUT=1800`. Reasons for stop must name whose budget; "backend silent" and "phase timeout" are different stops; no strike → breaker not opened (struck counted once per call).

## Judge / gates
- Judge runs only if extraction is non-empty (`judge_skipped_empty`). Final answer is final; `corrected` still lands in `working.json` even when `verified=true`.
- Judge tokens: `JUDGE_MAX_TOKENS=2000` (6000 in reasoning mode).
- Post-judge gate: ticker name — explicit code wins (alias/exact/token; fuzzy not overwriting); bare `target_pct` must match source context and quote (descriptive words like "опережает индекс" OK, apсайd words like "потенциал/может вырасти" zero the pct) → `gate_pct_dropped`.

## Laya / text extraction race
- Text without attachments → Laya decide → bond/stock branch → extraction race (two backends; first non-empty valid wins) → defer/fallback.
- Answer format is NOT JSON: lines `Бумага:` / `Цена:` / `Потенциал роста:` / `Горизонт:` / `Обоснование:`; `RACE_MAX_TOKENS=350` hard cap; parser tolerant, rejects incomplete templates (`<...>` or filler words → None → fallback to old JSON agent); repeated blocks deduped; «шорт» in Obosnovanie → short.
- One leg ≠ race (`_single_leg_call`): runs in worker thread, `RACE_TIMEOUT=240` includes slot wait; leg dropped → fallback path.

## Strategy: no numbers in source → forecast
- If source has no numbers (outlook/volumes/news only) → write forecast: green level at current price, sid `…прогноз_на_год`, stop by owner rule (long ×0.9 / short ×1.1), horizon = 1 year from news date. Implemented in `lib/stages.py::_process_signal`. Strategy doc: strategy.md §1.0.

## Run journal & metrics
- Every run writes `logs/run_<ts>.{log,jsonl,run}` + `logs/LATEST`; raw texts never truncated.
- After any run: `python -m lib.replay blame` before fixing. Metrics in `temp/metrics.json`.

## Ops quick facts
- MOEX: sequential with 5s pause; never parallel.
- Images >800px → LM Studio HTTP 500 (no fallback). Images down to `IMG_MAX_DIM=1000`.
- PDF: text layer first; vision only if layer absent/invalid (encrypted / too few chars / low good-ratio).
- Telegram: PROXY first (15s), direct fallback (5s).
- Bonds: `coupon_schedule()` = `COUPONVALUE` from securities, else `bondization.json` (floaters/OFZ-PK, cached `temp/bondization_cache.json` 7d); unknown future coupons estimated from last known and marked «оценка».

## Skills
- `signal-processing` (ticker/check), `telegram-poller` («запусти анализ»), `chat-export` (ПУТЬ), `bond-check` (облигации), `targets-manager` (TARGETS files). Load when triggered.

## Key files
- `pipeline.py` (thin entry) · `lib/` (config, llm, agent, attachments, sources, working, targets, prices, tickers, stages, metrics, runlog, replay, fslock, instruments, bonds, moex) · `working.json` · `TARGETS/TARGET_<T>.lua` · `broker.txt` · `bonds.txt` · `strategy.md` · `problems.md`.
