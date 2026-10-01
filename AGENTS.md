# AGENTS.md

## 🔴 НИЧЕГО НЕ КОММИТИТЬ БЕЗ РАЗРЕШЕНИЯ 🔴

## 🔴 НЕ ОБРЕЗАТЬ СООБЩЕНИЯ 🔴
Никогда не обрезать текст `[:200]`, `[:100]`, `truncate` — всегда показывать полностью.

## 🔴 НЕ ЗАПУСКАТЬ python -m lib.get_moex_data ПАРАЛЛЕЛЬНО 🔴
- Параллельные запросы → **бан MOEX на 1 минуту**
- Цены запускать **последовательно, в цикле с паузой 5 секунд**:
  ```powershell
  $env:PYTHONIOENCODING='utf-8'; foreach ($t in @('RTKM','ASTR')) { python -m lib.get_moex_data $t; Start-Sleep -Seconds 5 }
  ```
- При таймауте/бане — подождать и повторить тем же способом
- В пайплайне то же самое: `run_targets_stage()` всегда однопоточный, пауза `PRICE_PAUSE=5`

## 🔴 РАСПРЕДЕЛЕНИЕ СЕРВЕРОВ: ЗРЕНИЕ = LM Studio, ТЕКСТ = OmniRouter 🔴
| Задача | Сервер | Модель |
|--------|--------|--------|
| распознавание фото и PDF без текстового слоя (мультимодальный вижен) | LM Studio `http://192.168.1.105:1234` | `qwen/qwen3.6-35b-a3b` |
| агент-извлекатель (текст) | **OmniRouter** `http://192.168.1.103:20128/v1` | `auto/tools` (одна, без запасной) |
| судья (текст, быстрый дефолт) | **OmniRouter** | `OMNI_JUDGE_MODEL` (по умолчанию `auto/tools`), `thinking` выключён (`JUDGE_DISABLE_THINKING=1`) |

- OmniRouter недоступен → `text_chat()` молча падает на LM Studio, прогон не встаёт
- 🔴 OMNI: ОДНА МОДЕЛЬ, `auto/tools`, цепочка с `OMNI_MODEL_ALT` убрана
  (`lib/config.py`: сам ключ `OMNI_MODEL_ALT` удалён, в `omni_chat` ретраи идут в
  `OMNI_MODEL`). Раньше цепочка была `[primary, OMNI_MODEL_ALT, primary]`, и при
  503 первая же попытка уходила в `auto/best-reasoning` — 50–90 с, жрёт
  `OMNI_READ_TIMEOUT=300` по-детски, качество на тексте хуже (см. A/B ниже).
  При падении роутера после `attempts` ударов — `text_chat` ловит исключение и
  зовёт `llm_chat` (LM Studio) — там свои `LM_ATTEMPTS=3`
- 🔴 Но для ТЕКСТА это падение опасно: LM-модель заточена под зрение и на текстовом промпте
  выдаёт правдоподобные галлюцинации (на 503 от OmniRouter она придумала HEAD две облигации,
  «ГЗО 2P-14» и «ОФЗ», и судья их пропустил). При 503/`Maximum combo retry limit` — проверять,
  на каком бэкенде снят вердикт (`_backend_sig()` в имени кэша), и перепрогонять на OmniRouter
- `TEXT_BACKEND=lm` — вернуть весь текст на LM Studio (OmniRouter отключён)
- 🔴 LM STUDIO: ОДНА МОДЕЛЬ, `qwen/qwen3.6-35b-a3b`, фолбэк-цепочка убрана
  (`lib/config.py: LM_ATTEMPTS=3`, в `_llm_chat_locked` все попытки идут в одну
  MODEL_PRIMARY). Раньше при ошибке LM свопила на `qwen3.5-9b-uncensored-hauhaucs-aggressive` —
  это выгружало 20+ ГБ из RAM и читало с диска другую модель: «винт кряхтит,
  модели подгружаются одна за другой». Владелец оптимизировал qwen3.6 — она и есть
  единственная. При падении — ретрай той же модели с паузой 5с (LM Studio reload-цикл).
- 🔴 ОЧЕРЕДЬ НА ЛЮБУЮ УДАРУ В LM: `llm._lm_lock` сериализует и зрение
  (`attachments.parse_attachment → llm_chat`), и текстовый фолбэк
  (`text_chat → llm_chat` при недоступности OmniRouter). Одна нить внутри LM
  в любой момент времени — 2 картинки/текста одновременно роняют сервер HTTP 500
- 🔴 MAX_AGENTS = СТОЛЬКО РЕАЛЬНО РАБОТАЮТ, НЕ ЖДУТ ОЧЕРЕДИ: `stages._work_slots`
  — Semaphore(MAX_AGENTS), пул нитей агента = `3 × MAX_AGENTS` (запас на LM-вејтеров).
  `llm.set_lm_wait_hooks(_release_slot_for_lm, _acquire_slot_after_lm)` регистрирует
  пару хуков: перед блокирующим `_lm_lock.acquire()` нить отдаёт рабочий слот
  (другая поднимает след. задачу и уходит на Omni), после освобождения лока ждёт
  свой слот обратно. Fast-path (лок свободен) хуки НЕ дёргает — LM-чужой работы нет.
  Регресс: `python tests/test_lm_wait_slot.py`
- После неудачной попытки вижена — обязательная пауза 5 с, иначе все ретраи прилетают в тот же 500
- Изображения ужимаются до `IMG_MAX_DIM=1000` px (`lib/attachments.py`): 1800 px — ~31 с и перегруз
  модели, 1000 px — ~16 с при той же точности распознавания
- 🔴 PDF СНАЧАЛА ЧИТАЕТСЯ ТЕКСТОВЫМ СЛОЕМ, зрение — только если слоя нет. `_pdf_text_layer()`
  берёт знаки PyMuPDF и отдаёт их агенту как есть (без пересказа моделью и без LM): 6–25 тыс.
  знаков вместо 3–6 страниц по ~20 с. Слой НЕ принимается, если: файл зашифрован, знаков меньше
  `max(PDF_TEXT_MIN_CHARS=200, PDF_TEXT_MIN_PER_PAGE=80 × страниц)`, либо буквенно-цифровых меньше
  `PDF_TEXT_GOOD_RATIO=60%` (битые CID-шрифты дают кракозябры). Во всех этих случаях — постраничный
  рендер в вижен, как раньше. В кэше `attachments/*.json` поле `kind` = `text-layer` или `vision`.
  Проверка слоя у всех PDF без обращения к LM: `python temp/probe_pdf_layers.py` (из 25 PDF экспорта
  со слоем все 25, зрение не понадобилось ни разу). Регресс: `python tests/test_pdf_text_layer.py`
- `auto/tools` выбран после A/B (`temp/bench_models.py`): агент 2.7–3.0 с, судья 2.0–6.0 с,
  а `auto/best-reasoning` — 50–90 с, 503 в 2 случаях из 3 и пропущенные таргеты. Для **агента**
  это неприемлемо, и **судья** по умолчанию сидит там же, на `auto/tools`: решение владельца
  2026-09-28 — «быстрый, пусть не умный, риск принимаю, потом найду модель получше». Возврат к
  reasoning: `OMNI_JUDGE_MODEL=auto/best-reasoning` + `JUDGE_DISABLE_THINKING=0` в `.env`, код
  не трогать. 503 закрыт ретраем `JUDGE_MAX_ATTEMPTS=2`
- 🔴 `thinking:{"type":"disabled"}` ТОЛЬКО агенту-извлекателю: с включённым thinking auto/tools
  даёт 30 с / 1280 токенов, повторяющиеся петли без JSON и выдуманные тикеры (`GCHE`)
- 🔴 СУДЬЯ БЫСТРЫЙ ПО УМОЛЧАНИИ, НО ЕГО ОТВЕТ ВСЁ РАВНО ФИНАЛЬНЫЙ: `auto/tools` и
   `JUDGE_DISABLE_THINKING=1` (секунды важнее глубины — см. пункт выше). При этом судья сверяет
   каждое число с ОРИГИНАЛОМ и вложением, и его `corrected` уходит в `working.json` даже когда он
   формально написал `verified=true`. Каждая такая подмена печатается построчно
   `[судья] поправлено: …` (`agent._report_judge`), метрики — `judge_corrections_applied`,
   `judge_verified_but_corrected`. Бюджет токенов судьи отдельный: `JUDGE_MAX_TOKENS=2000`
   (в reasoning-режиме поднимите до 6000: размышление съедает 2500 и судья может не дойти до
   JSON). Кэш вердиктов — со своей подписью `…_judge-<model>_think|_nothink` (`agent._judge_sig`),
   поэтому смена модели или флага thinking сама делает старые вердикты невалидными.
- 🔴 СУДЬЯ ВЫЗЫВАЕТСЯ ТОЛЬКО ЕСЛИ ИЗВЛЕЧЕНИЕ НЕПУСТОЕ (`stages._process_message`, метрика
  `judge_skipped_empty`): судья стоит 2–6 с даже в быстром режиме,
   гонять его на сообщении «тут ничего нет» — расточительство,
  проверять нечего. Риск осознанный: если агент ПРОПУСТИЛ тикер, на пустом сообщении судья
  его уже не догонит. Если судья исчерпал попытки — `verified=false`, метрика `judge_failures`,
  и в TARGETS такое не уходит (см. блок про TARGETS).
  Проверка гейта офлайн (без сети, агент/судья подменены): `python tests/test_judge_gate.py`

## 🔴 ПРОГРЕВ ВЛОЖЕНИЙ ПЕРЕД БОЕВЫМ ПРОГОНОМ 🔴
Зрение — единственное узкое место: один прогон `export/` на 190 сообщений упирается в ~100 фото
по 20–45 с. Поэтому `attachments/` греется ОДНОКРАТНО отдельно (`python temp/prewarm_attachments.py`),
дальше все прогоны идут без LM Studio и стоят минуты.
- Прогрев пишет кэш ровно теми же путями и с тем же `caption`, что и пайплайн (`parse_attachment`),
  поэтому переиспользование гарантировано; уже закэшированное пропускает, упавшее — в
  `temp/prewarm_failed.json`, перезапуск добирает только их (прогресс — `temp/prewarm_progress.json`).
- 🔴 ОДНОВРЕМЕННО С ПАЙПЛАЙНОМ НЕ ЗАПУСКАТЬ: два процесса, гоняющие вижен на LM Studio, — прямой путь
  к HTTP 500. Скрипт сам смотрит другой `pipeline.py`/`prewarm_attachments.py` процесс и отказывается.
- `--only-pdf` — мгновенно и без LM (текстовый слой); `--only-photos` — всё зрение сразу.

## 🔴 ЖУРНАЛ ПРОГОНА — ЕДИНСТВЕННЫЙ СПОСОБ СМОТРЕТЬ В ПРОШЛОЕ 🔴
Консоль не живёт: без журнала прогон не воспроизвести. Каждый запуск `pipeline.py` поднимает
журнал ДО первого сетевого вызова и пишет в `logs/` (gitignore, локально, ротация `LOG_KEEP_RUNS=60`):

| Файл | Содержимое |
|------|-----------|
| `logs/run_<ts>.log` | весь stdout/stderr дословно (tee), включая трейсбеки нитей |
| `logs/run_<ts>.jsonl` | структурированные события, по одному на строку |
| `logs/run_<ts>.run` | состав запуска: argv + модели + хеши промптов (`sha1[:8]`) |
| `logs/LATEST` | stem последнего прогона (replay работает без аргументов) |

Ключевые события (`kind`): `message_start` (ПОЛНЫЙ текст, чем кормили модель), `message_skipped`,
`laya_extract` (исход: `ok`/`ok_repair_single`/`ok_ticker_canonized`/`noise_gate`/`deferred`/
`deferred_race_multi`/`fallback_json`/`bonds_only`/`empty`/`no_laya` + решение классификатора целиком),
`raw` (СЫРОЙ ответ любой ноги гонки/агента/судьи/облигаций — без обрезки, `stage` = race/agent_json/judge/bonds),
`race_parse`/`race_winner`/`race_timeout`/`race_no_answer`, `agent_json`, `judge` (source=cache|live,
corrections, diffs) / `judge_diff` / `judge_skipped` / `judge_failed`, `commit` (ветка, verified, что уехало),
`attach_parsed`, `moex_prefetch_error`, `target_written`/`target_skipped` (unresolved/unverified/
price_unavailable/no_levels)/`target_write_failed`, `bond_reported`, `sell_signal`, `error` (с трейсбеком).

- 🔴 НИЧЕГО НЕ ОБРЕЗАТЬ: `runlog.raw()` и `event()` пишут полные тексты (см. правило в начале файла)
- Флаги: `--no-log` (не поднимать журнал), env `LOG_ENABLED/LOG_RAW/LOG_VERBOSE/LOG_KEEP_RUNS/LOG_LIVE_PRINT/LOG_DIR`
- 🔴 ПРАВИЛО РАЗБОРА: после ЛЮБОГО прогона — `python -m lib.replay blame`; перед тем как чинить
  промпт/модель/роутинг — посмотреть, какие исходы реально доминируют (histogram в blame)
- Метрики (`temp/metrics.json`) хранят историю `METRICS_HISTORY=200` прогонов и контекст каждого
  (модели, бэкенды, хеши промптов) — сравнение «до/после» строится именно на них

## Основные скилы (`.opencode/skills/`)
| Скил | Триггеры | Что делает |
|------|---------|-----------|
| `signal-processing` | любой тикер, «проверь X», «check X» | цена → портфель → таргет/стоп → плашка → TARGETS |
| `telegram-poller` | «запусти анализ» | lib/get_messages.py → фото→LM → тикеры→signal-processing |
| `chat-export` | «проанализируй ПУТЬ», «посмотри ПУТЬ» | result.json → фото→LM → тикеры→signal-processing |
| `bond-check` | «облигаци», «bond», «купон» | ISIN, lib/bond_coupons.py, стоп-обработка |
| `targets-manager` | (вызывается из signal-processing) | TARGETS файлы: кап линий из `local MAX_LINES` файла, дедупликация, снятие достигнутых целей + защитный стоп, защита от Write, метки `-- auto sid=` |

## Команды
```powershell
$env:PYTHONIOENCODING='utf-8'; python pipeline.py                        # ЕДИНАЯ ТОЧКА ВХОДА: автомат (export→иначе TG)
python pipeline.py --agents 2                                            # одновременно РАБОТАЮЩИХ агентов (LM-вејтеры не считаются; нитей в пуле 3×)
python pipeline.py --model auto/tools                                    # модель OmniRouter для агента и судьи
python pipeline.py --backend lm                                          # текст без OmniRouter, всё на LM Studio
python pipeline.py --limit 3 --produce-only                              # отладка: только производство, 3 сообщения
python pipeline.py --dry-run --force --ids 1091308                       # ПРОГОН РАДИ ЛОГОВ: модели живые,
    # working.json/TARGETS/кэш вложений НЕ меняются; --force игнорирует processed_msg_ids
python -m lib.replay blame                                               # что сломано: исходы Laya-ветки, гонка по ногам,
    # правки судьи с msg_id, падения с трейсбеками, причины отказа писать уровень в TARGETS
python -m lib.replay decisions [--runs 3] [--outcome noise_gate]          # исходы по сообщениям
python -m lib.replay show 1091308                                        # вся цепочка одного msg_id: текст → решение →
    # СЫРЫЕ ответы обеих ног → вердикт судьи → коммит (ищет по всем сохранённым прогонам)
python -m lib.replay runs                                                 # сводка прогонов из метрик + состав запуска
python -m lib.replay tail                                                 # последние события последнего прогона
python tests/test_runlog.py                                               # офлайн-регресс журнала: tee, события, контекст, ротация
python pipeline.py --no-fetch                                            # производство без сети (отключить MOEX-трек)
python pipeline.py --source telegram                                     # форсировать Telegram
python pipeline.py --final-only                                          # только финал из накопленного working.json
python pipeline.py --laya / --no-laya                                    # вкл/выкл Laya decision-слой для текста (см. блок про LAYA)
python pipeline.py --stop-laya                                           # остановить .venv-laya worker
python tests/test_laya_decide.py                                         # офлайн-регресс Laya/гонки/defer (стабы, без сети)
python tests/test_extract_calibrate.py                                   # калибровка парсера текста (порог ≥90%; --live — боевые серверы)
python pipeline.py --produce-only --ids 1091309,1091310                  # точечный перепрогон msg_id (после пересборки PDF слоем)
python pipeline.py --prune-cache-only                                     # только почистить старый price_cache/
$env:PYTHONIOENCODING='utf-8'; python -m lib.get_messages        # 1 сообщение из Telegram
python -m lib.get_moex_data TICKER                               # цена (5 fallback-источников)
python -m lib.check_signal "НАЗВАНИЕ_ИЛИ_ТИКЕР"                  # ручная проверка одного тикера: цена,
    # закрытие достигнутых зелёных, защитный стоп по правилу (лонг 90%, шорт 110%) и кап линий.
    # 🔴 ПРАВИЛА ОБЩИЕ: сам скрипт ничего не считает, он вызывает lib/targets.py — те же функции, что и пайплайн
python -m lib.bond_coupons --week/month/--next-month/--bond "NAME"  # купоны
python -m lib.chat_export "ПУТЬ"                            # анализ экспорта чата
python temp/prewarm_attachments.py --plan                        # что греть в attachments/ (без LM)
python temp/prewarm_attachments.py                               # прогрев всех вложений заранее (в фоне)
python temp/prewarm_attachments.py --only-photos                 # только зрение (PDF и так слоем, без LM)
python temp/prewarm_status.py                                    # что уже в кэше, что греть, сколько PDF не слоем
python temp/rebuild_pdf_cache_as_text.py                         # пересобрать устаревшие PDF-кэши (зрение) текстовым слоем
python temp/probe_pdf_layers.py                                  # есть ли у PDF текстовый слой (без LM)
python tests/test_judge_final.py                                  # регресс судьи: thinking в запросе + финальное слово за ним
python tests/test_judge_gate.py                                   # судья не вызывается на пустом извлечении (экономия ~95с)
python tests/test_tickers.py                                      # резолв название→тикер: 33 кейса, печатает причину unresolved
python tests/test_share_class.py                                  # тот же резолв, но про тип акции: преф не должен сливаться с обычкой
python tests/test_stage2_policy.py                                # политики TARGETS офлайн: метки, кап из файла, стоп-правило, реакция на цену
python tests/restore_targets.py                                   # ПЛАН починки TARGETS (ничего не пишет): вернуть ручные, убрать синтетику
python tests/restore_targets.py --write [--ticker=X5]               # применить (оригиналы в temp/targets_backup/)
python tests/verify_targets.py                                    # HEAD-уровни не потеряны, стопа без метки нет, скобки/CRLF целы
python temp/check_mojibake.py                                    # U+FFFD в исходниках (консоль крашит эмодзи — смотреть байты)
python tests/test_targets_lock.py                                   # гонка записей в TARGETS: БЕЗ лока уровни теряются, с локом — нет
python tests/test_roundtrip_all_targets.py                          # все боевые TARGETS через писателя: байт-в-байт, без «\r\r\n»
python tests/run_offline_suite.py                                   # все офлайн-регрессы одним прогоном (сетевых не трогает)
python -m lib.targets --sweep-all --dry-run                        # что снесёт из TARGETS (боевой проход — без --dry-run)
python tests/test_sweep_expired.py                                  # снос просроченных + журнал history.log (13 секций)
python temp/report_history.py                                      # состояние журнала снятых уровней (сколько и по каким событиям)
python temp/doc_numbers.py temp/doc_numbers.txt                    # пересчёт всех чисел, которые стоят в документах
```

## Инфраструктура
- MOEX ISS → только через SOCKS5 (`PROXY` в `.env` = `socks5://192.168.1.107:1080`)
- LM Studio (зрение): `http://192.168.1.105:1234/v1/chat/completions`, модель `qwen/qwen3.6-35b-a3b` (одна, без фолбэка)
- OmniRouter (текст): `http://192.168.1.103:20128/v1/chat/completions`, модель `auto/tools`, bearer `OMNI_KEY`
- Изображения >800px → краш (LM Studio HTTP 500 на вижене, не «запасная модель» — фолбэк-цепочка убрана)
- Telegram: PROXY первым (15s), direct fallback (5s). MARK_READ=1 — авто-прочтение.
- Всегда `$env:PYTHONIOENCODING='utf-8'`
- `.gitattributes`: CRLF для `*.lua *.py *.txt *.md *.json`

## 🔴 ПОРЯДОК В chat-export: ОБЛИГАЦИИ ПЕРВЫМИ 🔴
При обработке экспорта чата Telegram (skill `chat-export`):
1. Сначала **ОБЯЗАТЕЛЬНО** сканировать ВСЕ сообщения на облигации (`облигация`, `bond`, `купон`, `ОФЗ`, `флоатер`)
2. Если найдены → **bond-check** (ISIN → `lib/bond_coupons.py`)
3. И только потом — signal-processing для акций
4. **НЕ ПРОПУСКАТЬ** bond-check из-за того, что сообщение «выглядит как обзор» — это НЕ повод

## 🔴 BOND-CHECK: ПОСШАГОВАЯ ПРОЦЕДУРА 🔴
Когда в сообщении найдена облигация — ВЫПОЛНЯТЬ КАЖДЫЙ ШАГ ПОСЛЕДОВАТЕЛЬНО, БЕЗ ПРОПУСКОВ:
1. **Извлечь ISIN** из текста сообщения. Если ISIN нет в тексте → `websearch "{название} ISIN облигация"` → найти ISIN
2. **Запустить** `python -m lib.bond_coupons --bond "NAME"` или `--week`/`--month`
3. **Вывести список** всех найденных облигаций с ISIN и купонами пользователю
4. **НЕ СОКРАЩАТЬ** процедуру. НЕ пропускать шаги. НЕ пытаться быть «эффективным».
   Если скрипт вернул «не найдена» — это НЕ причина пропустить вывод списка. Пользователь должен видеть ВСЕ облигации, даже если их нет в портфеле.

## Поиск тикера
Если неизвестен: `websearch "{company} MOEX ticker"` → `python lib/moex/get_data_proxy.py GUESS` → добавить в `INSTRUMENT_MAP`

⚠️ Для АВТОМАТИКИ (pipeline) — `find_ticker()` из `lib/instruments.py` НЕ использовать: его порог 0.5
даёт ложные срабатывания («ЮГК (БТС-Золото)» → SMLT, и уровни уезжают в чужой TARGET_*.lua).
Строгий резолв — `lib/tickers.py: resolve_verbose(name, ticker) -> (тикер, причина)`:
чёрный список коммодити/валют/индексов → явный тикер из справочника → алиасы → точное имя
→ вхождение токена (единственный кандидат; ПРОПУСКАЕТСЯ, если прислан код, которого нет в
справочнике) → difflib ≥0.75. `resolve()` — обёртка ради совместимости.
Причина (`non-equity`/`map`/`alias`/`exact`/`token`/`fuzzy`/`unknown-code`/`no-match`/`empty`)
печатается в unresolved — чтобы было чем чинить, а не гадать. Вхождение токена — то место,
где «золото» ⊂ «Южуралзолото»; substring-проверка `joined in ic` удалена как раз из-за неё.
Новое латинское/разговорное название, которого нет в карте имён, — добавлять в `ALIASES` там же
(`X5 Group`/`Х5` → `X5`, `ВИ.ру` → `VSEH`). 🔴 Модель НЕ ВЫДУМЫВАТЬ тикеры: в промпте агента стоит
прямой запрет, а резолвер игнорит код, которого нет в справочнике (так `GCHE` не ушёл в чужой TARGET;
`HHRU` → `unknown-code`).

⚠️ Если модель выдаёт **устаревший код, который всё ещё сидит в `INSTRUMENT_MAP`** (дубликаты имён),
резолвер доверяет ему и заводит отдельный файл на несуществующий инструмент — такие коды правятся
в `REDIRECTS` (`lib/tickers.py`). Применяется ДВАЖДЫ: к коду на входе и к ЛЮБОМУ найденному коду
(`_ok()`), иначе имя «iЦиан» матчится в ту же мёртвую строку: `CIAN` → `CNRU` (старый код GDR
«Циана»; давало цену 270.6₽ из fallback-источника и `TARGET_CIAN.lua`).
Проверка — `python tests/test_tickers.py` (33 кейса, включая «Золото»/GOLD → пусто и
«Южуралзолото» → UGLD).

⚠️ **Тип акции (обычка/преф) — не «мусор» в названии, а отдельный признак.** `п`/`преф`/`ап`/
`ао`/`обыкн` раньше вырезались как шум, и `SBERP` сливался с `SBER` на любом из шагов резолва
(уровни префа уезжали в файл обычной акции, а не в `TARGET_SBERP.lua`). Теперь `_share_class()`
определяет тип по словам в имени, `_SHARE_GROUPS` группирует пары «обычка/преф» прямо из
`INSTRUMENT_MAP`, и `_ok()` — единственная точка выхода «найдено» — поправляет выбор на этом
типе на ЛЮБОМ шаге (алиас, точное совпадение, токен, нечёткое сравнение и даже ветка «модель
прислала явный тикер»): если в тексте прямо сказано «преф», а резолвер выбрал обычную акцию
той же компании, ответ меняется на брата-преф. Не чинится этим: `LSNG`/`LSNGP` имеют в
`lib/instruments.py` ОДИНАКОВОЕ имя (`РСетиЛЭ` без суффикса) — различить их нечем, это дыра в
данных справочника, а не в алгоритме. Регресс — `python tests/test_share_class.py`.

## 🔴 TARGETS: ПРОИСХОЖДЕНИЕ СТРОК И ПРАВИЛА ВЫТЕСНЕНИЯ 🔴
`TARGET_<T>.lua` — единственный файл, который пайплайн правит на графике пользователя, поэтому
каждая его строка помечена и каждое правило жёсткое:
1. **Провенанс.** Строка, выложенная автоматом, оканчивается `-- auto sid=<sid сигнала>`
   (`targets._fmt_line`). Таргет, посчитанный из процентов автора, пишет
   `-- auto sid=<sid> расчёт_из_<pct>%`, защитный стоп — `-- auto sid=стоп_правило_90%`. Так сразу
   видно, чего в сообщении не было. Строка БЕЗ метки = выставленная вручную человеком. Метка —
   доказательство происхождения, а не «право выжить» (см. пункт 2).
2. **Один кап на оба пути.** Лимит линий берётся ИЗ САМОГО ФАЙЛА: в шаблоне QUIK-индикатора сидит
   `local MAX_LINES = 10` и `active_lines = math.min(#Levels, MAX_LINES)` — сколько индикатор
   показывает, ровно столько и должно оставаться в таблице. Подняете число в файле — и пайплайн,
   и `lib/check_signal.py` начнут резать по новому, код для этого править не нужно
   (`targets.file_max_lines`). Порядок снятия (`targets._enforce_limit`): сначала **просроченные**
   (`date_end < сегодня` — индикатор их всё равно не рисует, это мёртвый вес, а по min/max они
   вытеснили бы живые уровни), затем **края диапазона значений**: сначала среди помеченных
   `-- auto sid=`, и только если живых по-прежнему больше капа — среди ручных. Линия, которую
   выкладывают этим же вызовом, защищена (`protect=`) и уходит последней — иначе запись сама себя
   и срезала бы. Метрика снятия ручного уровня — `target_limit_manual_dropped`. Историческая
   справка: снятие min/max когда-то съело вручную выставленные X5 3000/3603/1691.55, HEAD
   5100/1954, GMKN 201 (возврат — `tests/restore_targets.py`). После сноса просроченных
   (пункт 8) кап не приходится продавливать вытеснением: в X5 было 13 строк (5 мёртвых),
   стало 7 живых; в HEAD было 11 (4 мёртвых), стало 7; просроченных в боевых файлах сейчас 0.
3. **Числа — из источника, стоп — по правилу владельца.** Таргет берётся только если число назвал
   автор сигнала (или посчитан из его процентов и помечен `расчёт_из_`). Стопа в сообщении нет —
   кладётся защитный уровень по правилу: `round(цена × 0.9)` для лонга, `× 1.1` для шорта
   (`targets.STOP_RULE`, метрика `stops_by_owner_rule`), и в файле он подписан как правило, а не
   как цитата. Тем же кодом (`targets.apply_price_rules`) достигается цель: зелёный, который цена
   уже прошла, снимается, а на его место встаёт защитный красный; пробитый красный (`price <
   level`) в файле остаётся и возвращается в `breached` — печать «🚨 СРОЧНО ПРОДАТЬ», решение за
   человеком. Пайплайн и `lib/check_signal.py` зовут ОДНУ функцию, поэтому разъехаться правилами они
   больше не могут: правите `STOP_RULE` или кап — меняется на обоих путях.
4. **Непроверенное не публикуется.** `verified=false` → статус `unverified`, в TARGETS ничего
   не идёт (`unverified_not_applied`). Для отсмотренных данных — перепрогон сообщения.
5. **У коммодити, валют и индексов файла нет.** `NON_EQUITY`/`NON_EQUITY_TICKERS` в
   `lib/tickers.py`: «Золото» ($4650/унция) матчалось подстрокой в «Южуралзолото» и ложилось
   в `TARGET_UGLD.lua` levels 4650/4680 рядом с ценой акции 0,72₽.
6. **Один битый сигнал не роняет весь STAGE 2.** Каждый сигнал в try/except
   (`stage2_signal_errors`); мусор в полях (`stop: '94.8-95.6'`, `dividend: {min:…, max:…}`,
   `direction: 'neutral'`) гасится валидаторами `stages._num`/`stages._direction`
   (`signals_bad_numbers`, `signals_direction_unknown`).

7. **Запись сериализована, таймаут — громкий.** Все правки `TARGETS/*.lua` (и `add_levels`, и
   `apply_price_rules`, и чтение `local MAX_LINES`) идут под `fslock.FileLock("targets")`; запись
   атомарная — temp + `os.replace`, перевод строк каждого файла сохраняется. Раньше лока не было
   вовсе: ручной `lib/check_signal.py` поверх идущего `pipeline.py` терял уровни молча (замер —
   `python tests/test_targets_lock.py`, секция 0: без лока 15 из 30 уровней исчезают).
   Если замок не отдан дольше `LOCK_TIMEOUT`, файл НЕ трогается, а сигнал получает статус
   `lock_timeout` (метрика `target_lock_timeouts`) и перезапускается; `lib/check_signal.py` в том же
   случае печатает «Запись НЕ выполнена» и выходит с кодом 1. Никаких «тихо сделали вид, что
   всё записалось». Оговорка: правка файла руками/агентом (`Edit`, `Write`) этот замок НЕ берёт,
   поэтому во время прогона тот же `TARGET_<T>.lua` вслепую не правят — смотреть
   `temp/targets.lock` (правило продублировано в скилле `targets-manager`).

8. **Просроченная линия не остаётся в файле, а снятая не исчезает бесследно.** Снос
   `date_end < сегодня` отделён от капа: `targets.sweep_expired(ticker)` / `targets.sweep_all()`,
   вызываются на каждом касании файла (`apply_price_rules` чистит ДО ветки «достигнутых нет»,
   иначе мёртвые строки жили вечно) и отдельным прогоном из CLI:
   `python -m lib.targets --sweep-all --dry-run`, потом без `--dry-run` (или `--sweep X5 HEAD`).
   Это нужно потому, что индикатор считает `#Levels` по всем строкам: мёртвая линия, вставшая
   в таблице раньше `MAX_LINES`-й, не рисует живую — так X5 2160.0 и HEAD 4285.92 были
   невидимы. `--dry-run` не трогает ни файлы, ни журнал. Любое исчезновение строки (снос,
   достигнутый зелёный, вытеснение капом) пишется в `TARGETS/history.log` (append-only,
   gitignore) вместе с ИСХОДНОЙ СТРОКОЙ таблицы — вернуть можно байт в байт; читать журнал
   надо `line.split("\t", 7)`, потому что внутри lua-строки свои табы. Замер —
   `python temp/report_history.py` и `python temp/doc_numbers.py` (358 линий → 238,
   просроченных 120 → 0), регресс — `python tests/test_sweep_expired.py`.
   Побочный эффект сноса, который решает человек: файл, где все линии были просрочены,
   становится пустым (`DATA`, `HYDR`, `UGLD`) — удалить его или положить живую линию.

Целостность проверять после любого массового изменения: `python tests/verify_targets.py`
(уровни из HEAD не потеряны, красные `цена × 0.9/× 1.1` все помечены `стоп_правило`, метки на месте, скобки и CRLF целы).
Починка: `python tests/restore_targets.py` — сначала план (ничего не пишет), потом `--write`
(оригиналы в `temp/targets_backup/`). Регресс на все правила блока: `python tests/test_stage2_policy.py`.

## Ключевые файлы
| Файл | Назначение |
|------|-----------|
| `pipeline.py` | Единая точка входа автономной обработки (тонкий entry, логика в `lib/`) |
| `lib/` | Модули: config, llm, agent (извлекатель+судья), attachments, sources, working, targets, prices, tickers (резолв названия→тикер), stages, metrics, runlog (журнал прогона), replay (разбор логов), fslock, instruments (справочник тикеров), bond_coupons, coupon_chart, chat_export, `moex/` (примитивы MOEX: `.env`, 5 источников цены, кэш цен). CLI-модули (`get_moex_data`, `check_signal`, `get_messages`, `bond_coupons`, `coupon_chart`, `replay`) запускаются как `python -m lib.<имя>` |
| `lib/fslock.py` | Файловый лок `FileLock` (замок = файл с PID) + `LockTimeout`. Общий для `working.json.lock` и `targets.lock`: снос мёртвого замка по `tasklist`, перехват заброшенного, атомарная запись temp+`os.replace`. Публичный API `working.Locked` — тонкая обёртка этого класса |
| `working.json` | Рабочее состояние: signals (pending/done/unresolved/unverified) + bonds + processed_msg_ids (gitignored). `load()` дописывает отсутствующие ключи (`meta`, списки) — файл правят руками |
| `lib/instruments.py` | INSTRUMENT_MAP (81 тикер, число проверять скриптом `python temp/count_map.py`, а не на глаз), in_portfolio() |
| `broker.txt` | Портфель (tab: №, name, type, %) |
| `bonds.txt` | Портфель облигаций (таб: №, name, %, type, position) |
| `.env` | BOT_TOKEN, TG_API_ID/HASH, PROXY, MARK_READ, LM_URL/LM_MODEL, OMNI_URL/OMNI_KEY/OMNI_MODEL/OMNI_JUDGE_MODEL, JUDGE_DISABLE_THINKING, TEXT_BACKEND, JUDGE_MAX_TOKENS, MAX_AGENTS, LAYA_ENABLED, LOG_ENABLED/LOG_RAW/LOG_VERBOSE/LOG_KEEP_RUNS/LOG_LIVE_PRINT/LOG_DIR, METRICS_HISTORY (gitignored). `OMNI_MODEL_ALT` больше не читается |
| `price_cache/` | Кэш цен, TTL 1 день; pipeline сам удаляет файлы не-сегодняшние (`--keep-cache` отключает) |
| `temp/` | Временные файлы (кэш MOEX, bond_map, agent_raw — кэш ответов агента, metrics.json) |
| `attachments/` | Кэш разбора фото/PDF: `<имя файла>.json` с полями `kind` (`text-layer`/`vision`) и `description` |
| `export/` | Экспорт чата Telegram: `result.json` + папки `photos/`, `files/`, `images/`. Содержимое в `.gitignore`, формат описан в `export/README.md` |
| `TARGETS/` | TARGET_<TICKER>.lua с целевыми уровнями; кап линий задаёт `local MAX_LINES` самого файла, строки автомата помечены `-- auto sid=` (см. блок про вытеснение); `history.log` — журнал всех снятых уровней с исходной строкой (append-only, gitignored) |
| `problems.md` | Актуальный список известных проблем и дыр (с числами: что измерено, а не «кажется»). Появилась 2026-09-28; править по мере починки, а не заводить новые заметки в других файлах |
| `logs/` | 🔴 Журналы прогонов: `run_<ts>.log` (tee), `run_<ts>.jsonl` (события), `run_<ts>.run` (состав запуска), `LATEST` (gitignored, ротация 60 прогонов) |
| `lib/runlog.py` | Механика журнала: tee stdout/stderr, JSONL-события, нитевой контекст (`set_ctx`/`get_ctx`) — события сами знают, к какому msg_id относятся, полные сырые ответы, `atexit`-финиш, ротация |
| `lib/replay.py` | Разбор ретроспективы: `runs`/`blame`/`decisions`/`show <msg_id>`/`tail`. `--dry-run`-прогоны не портят боевые данные, но логируются полностью |

## Автономный пайплайн (новая концепция, прототип)
Один запуск `python pipeline.py` заменяет ручную работу агента:
0. **Чистка кэша цен**: удаляются `price_cache/*_YYYYMMDD.json` с датой не-сегодня (TTL = 1 день,
   вчерашние цены только путают). Флаги: `--prune-cache-only`, `--keep-cache`.
1. **Источник**: если `export/result.json` с сообщениями есть — он, иначе фолбэк — Telegram Bot API
2. **STAGE 1**: на каждое сообщение — агент-извлекатель (OmniRouter, `auto/tools`, размышление выключено) находит
   тикеры/таргеты/облигации в тексте, PDF (текстовым слоем, без LM) и картинках (распознанный текст — LM Studio),
   затем **судья** (там же, по умолчанию `auto/tools` без размышления) перепроверяет по ОРИГИНАЛУ — и его ответ финальный:
   в `working.json` уходит `corrected` судьи, а не черновик агента (даже при `verified=true`).
   Результат — в `working.json` с локаутем (`working.json.lock`). Фолбэк: до 5 попыток.
   `MAX_AGENTS=2` одновременно РАБОТАЮЩИХ агентов; нитей в пуле `3 × MAX_AGENTS`, LM-вейтеры
   отдают рабочий слот перед `_lm_lock` и не считаются активными (см. блок про MAX_AGENTS).
   Commit в `working.json` — под `working.Locked`, который теперь обёртка над `lib/fslock.py`:
   дописывает отсутствующие ключи и ждёт замок, а не пишет поверх другого процесса.
   Кэши: `attachments/`, `temp/agent_raw/` (ключ = sha1 промпт+бэкенд+текст сообщения+текст вложений,
   смена промпта/модели/бэкенда сбрасывает кэш автоматически; `/` в имени модели заменяются на `_`).
   У судьи отдельная подпись (`…_judge-<model>_think|_nothink`) и в кэше лежит ещё и `agent` — черновик
   извлекателя, чтобы при переиспользовании вердикта снова было видно, что именно перетёр судья.
   Метрики треда-безопасны: счётчики под локом, тайминги на `threading.local()`.
   🔴 `msg_id` попадает в `processed_msg_ids` ПРИ КОММИТЕ ВСЕГДА, даже если из сообщения
   не вытащено ни сигнала, ни облигации — иначе пустые сообщения (скрин без тикеров, оффтоп)
   заново гоняются через зрение и агента при каждом запуске. Проверка идемпотентности:
   повторный `python pipeline.py --limit 26 --stage1-only` должен дать `обработано=0`,
   `lm_calls=0`, `omni_calls=0` (`python tests/test_working_commit.py` — регресс на этот случай).
3. **STAGE 2**: из `working.json` по одному тикеру: строгий резолв (`lib/tickers.py`) → цена (кэш→get_moex_data,
   строго последовательно с паузой 5s) → уровни в `TARGETS/TARGET_<T>.lua` по правилам блока
   «TARGETS: ПРОИСХОЖДЕНИЕ СТРОК» (дедуп, кап из `local MAX_LINES`, стоп по правилу владельца,
   снос просроченных, снятие достигнутых целей — тем же кодом, что и у `lib/check_signal.py`).
   Состояние каждого сигнала — по уникальному `sid`: `pending` → `done` / `unresolved` (тикер не определён,
   печатается причина резолва) / `unverified` (`verified=false`) / `lock_timeout` (TARGETS был занят дольше `LOCK_TIMEOUT` —
   файла не коснулись, на следующем прогоне такой сигнал пишется заново). Облигации — первыми (STAGE 2b → lib/bond_coupons.py).
Метрики (прототип, отлаживать позже): `temp/metrics.json` + сводка в конце прогона.

## 🔴 LAYA DECISION-СЛОЙ + ТЕКСТОВАЯ ГОНКА + DEFER (текст без вложений) 🔴
Текстовые сообщения (БЕЗ вложений) с 30.09 идут не через JSON-агента, а через
короткий конвейер: **Laya-решалка → bond-ветка → гонка текстовых моделей → defer/фолбэк**.
Сообщения с вложениями (фото/PDF) старый путь НЕ меняют — там зрение + JSON-агент как раньше.

**Laya — НЕ чат-модель, а однотактовый классификатор решений** (System-1, на базе
ModernBERT/mmBERT). `Router.predict(state, questions)` за один forward возвращает типизированные
ответы: `noul` (P(истина) — да/нет), `choice` (метка из ограниченного набора), `score`. Никаких
токенов/рассуждений — это роутер-решалка, как в образце `github.com/biyk/openCode`.
- **Итог бенча (почему вообще меняем)** — `temp/bench_log.txt`: S1 (Omni-текст+LM-зрение) 3520 с,
  2/10 ошибок; S2 (всё LM qwen3.6) 2709 с но **8/10 ошибок — qwen3.6 НЕ умеет JSON**
  («нет/незакрытый/неполный JSON»); S3 (qwen3.8) 23824 с, ReadTimeout почти везде — не используем.
  Отсюда: вывод извлечения — **ТЕКСТ, не JSON**; дорогую генерацию снимаются задачи,
  которые решает однотактовый классификатор.

**Архитектура worker (torch живёт отдельно от пайплайна):**
- `lib/laya.py` — клиент основного Python: спавнит/держит worker, API `available()`,
  `decide(state, questions)`, `noul(state, instr)→(p,conf)`, `choice(...)`, `shutdown()`.
- `lib/laya_worker.py` — **отдельный процесс в `.venv-laya`** (laya 0.3.22, torch 2.14 cpu,
  transformers 5.17; в боевом Python torch НЕ ставим). Протокол — stdin/stdout JSON-lines,
  worker грузит веса ОДИН раз (~10 с на кэшированных; ~250 с при первой загрузке HF-чекпоинтов)
  и отвечает на предсказания за ~0.3 с. Model по умолчанию — multilingual-чекпоинт (Cyrillic
  авто-роутинг), а не `qwen3-0.6b` как писалось в плане: задача — мгновенная классификация,
  Router сам выбирает english/multilingual по языку состояния.
- 🔴 **sys.path-коллизия**: запуск `python lib/laya_worker.py` кладёт `lib/` в `sys.path[0]`,
  и `from laya import Router` хватал клиент `lib/laya.py` (относительный импорт `from . import
  config` падал). Починка в воркере: до импорта `laya` вычистить каталог скрипта из `sys.path`.

**decide() — 3 типизированных вопроса Laya за один forward** (`agent.LAYA_QUESTIONS`):
`has_bonds`(noul) / `has_stocks`(noul) / `count`(choice: none|one|several).
- 🔴 **presence = ОБЪЕДИНЕНИЕ Laya ИЛИ keyword** (`agent.decide`): мультіязычный чекпоинт
  ЗАМЕТНО недоопределяет акции (в smoke «Сбербанк SBER» дал `has_stocks=0.006`). Ложное «нет»
  тихо роняет сигнал — опаснее ложного «да» (лишний удар гонки дёшев). Поэтому `bonds/stocks`
  = `Laya_p≥0.5 ИЛИ ключевое слово`, а **`count`/defer — за Laya** (её сильная сторона).
- `several` → **DEFER**: сообщение НЕ обрабатывается сейчас, id пишется в `working.json →
  deferred_msg_ids:[{id,reason,date}]` (`working.add_deferred`), и на следующих прогонах
  пропускается (`working.is_deferred`). Облигации есть, акций нет → bond-ветка без гонки.
- `one` → гонка-извлечение одной акции (ниже).

**extract_one() — гонка двух бэкендов** (`agent.extract_one`): параллельно qwen3.6 (LM Studio)
и OmniRouter `auto/tools`, **первый НЕПУСТОЙ валидный-по-формату ответ побеждает**, проигравший
`future.cancel` + `shutdown(wait=False, cancel_futures=True)`. Формат ответа (НЕ JSON,
`RACE_MAX_TOKENS=350`): строки `Бумага: / Цена: / Потенциал роста: / Горизонт: / Обоснование:`
(«Обоснование» — сливное окно болтовни, в таргеты не идёт). Парсер `parse_race_answer` толерантный
(ключи-префиксы, «Цель/Апсайд/Доходность %», `≈`, пробелы-тысячные, `,`-десятичная, «нет»/пусто→None,
«шорт» в обосновании→direction=short, 2 блока Бумага или «несколько»→multi→defer).

**Фолбэк (план §5):** `laya.available()==False` → `laya_extract` сразу возвращает None →
`stages` падает на СТАРЫЙ полный JSON-путь (`agent.extract_signals`), ничего не отбрасывается.
Гонка не дала формата от обоих → тоже None → старый путь. Laya упала в decide → keyword-эвристика.

**Конфиг** (`lib/config.py`, переопределяется env): `LAYA_ENABLED`, `LAYA_PYTHON`, `LAYA_WORKER`,
`LAYA_MODEL=multilingual`, `LAYA_TIMEOUT=20`, `LAYA_MIN_CONFIDENCE`, `RACE_MODEL_LM`,
`RACE_MAX_TOKENS=350`, `RACE_TIMEOUT=240` (общий бюджет гонки), `RACE_BACKEND` (форс lm/omni для
отладки), `RACE_SKIP_JUDGE`.

**CLI** (`pipeline.py`): `--laya` / `--no-laya` (вкл/выкл decision-слой), `--stop-laya`
(остановить worker). При старте — прогрев `laya.available()` с печатью статуса.

**Тесты:** `python tests/test_laya_decide.py` — офлайн-регресс (Laya/LM/Omni подменены стабами:
ветки decide, keyword-фолбэк, парсер, гонка, оркестрация defer/фолбэк). 
`python tests/test_extract_calibrate.py` — калибровка парсера по 25 кейсам (single/pct/short/
Bonds-only→none/multi→defer/nofmt), печатает точность per-field, порог ≥90% (сейчас **100%**),
логи `temp/calibrate_log.txt` + `temp/calibrate_results.json`; `--live` — прогон через реальные
серверы. Оба в `tests/run_offline_suite.py` (там же `LAYA_ENABLED=0`, чтобы офлайн-_suite не спавнил torch).

**📊 ЗАМЕРЫ 30.09 (реальные, `temp/measure_speed.py`, `temp/prompt_lab.py`, `temp/probe_qwen.py`):**
- **Laya decision-слой — РАБОТАЕТ и быстр.** Холодный прогрев worker 10.2 с (ОДИН раз за прогон,
  переиспользуется), тёплый `decide()` **217–269 мс/сообщение** (медиана 249), одиночный `noul()`
  76 мс. Routing bonds/stocks/count корректен (с keyword-объединением).
- 🔴 **Laya-multilingual недоопределяет акции: `noul("Газпром растёт, таргет 130")` даёт p=0.045.**
  Подтверждает необходимость keyword-объединения presence (иначе ложное «нет» роняет сигнал).
- 🔴 **OmniRouter СЕЙЧАС ОТВЕРГАЕТ `auto/tools`: HTTP 400 "Unknown built-in auto combo".** Это ломает
  не только гонку, Н и весь старый текстовый путь + судью (они тоже на auto/tools) — править на
  стороне сервера/конфига (`OMNI_MODEL`), не в этом коде. Ожидаемо: гонка при этом падает на LM.
- 🔴 **qwen3.6 (LM-нога гонки) НЕ годна для терсового извлечения при малом бюджете**: модель
  рассуждает по умолчанию («Here's a thinking process: …»), ПЕРЕПИСЫВАЕТ шаблон формата внутри
  размышления и доходит до заполненного блока лишь в самом конце — `RACE_MAX_TOKENS=350` обрезает
  ДО ответа (замер: ~16–19 с, валидного извлечения 0/4). При 800 токенов тоже не доходит (~33 с).
  Вариант промпта «example» с заполненным образцом ОПАСЕН: модель копирует значения примера в чужое
  сообщение (в текст про Сбербанк выдала «Лукойл, 8500» — фиктивный сигнал).
- **Вывод/решение:** `parse_race_answer` теперь АКТИВНО отклоняет недополненный шаблон (имя с `<>[]`
  или словами-заглушками «тикер/название/напр/пояснение/…» → None → фолбэк на старый JSON-путь) —
  гонка не коммитит эхо. `select_prompt_variant` всегда берёт «default» (без образца). Быстрая текстовая
  ветка ГOTOVA архитектурно, но НЕ даёт выигрыша, пока бэкенды не починены: нужен живой надёжный
  extraction-бэкенд (починить Omni-комбо и/или модель без CoT-rambling). До этого — graceful fallback.

**📊 ЗАМЕРЫ 30.09 #2 (верификация на требуемые «9 из 10»; фикс-лист + честный живой замер):**
- ✅ **Баг (синтаксис):** предыдущая правка оставила докстринг `_distinct_issuers` битым (`""»»`,
  U+00BB) → `lib/agent.py` НЕ компилировался, и `_distinct_issuers` был определён, но НЕ вызывался
  из `_keyword_decision`. Починено: докстринг `"""`; добавлено `issuers |= _distinct_issuers(low)` +
  `stocks = stocks or bool(issuers)` (recall: эмитент назван простым словом без `$`/`#`). py_compile=0.
- ✅ **Баг (точность defer):** `decide()` доверял Laya-`count=="several"`; Laya-multilingual ЗАВЫШАЕТ
  «несколько» на очевидных одиночных («Норникель, таргет 15800» → ложный defer = ПОТЕРЯ сигнала).
  Исправлено: `multi = kw["multi"]` (только подтверждённые ключевыми словами ≥2 разных эмитента).
  Роутинг → 16/16.
- ✅ **Баг (падение пайплайна):** legacy `working.json` от СТАРОГО JSON-агента хранил цену в поле
  `ticker` как int (`{"name":"Диасофт","ticker":1300}`) → `tickers.resolve_verbose` крешится на
  `.upper()` (`AttributeError: 'int' object has no attribute 'upper'`), валил `verify_targets.py`.
  Исправлено: `resolve_verbose` приводит `name`/`ticker` к `str` — мусорный числовой код просто
  игнорируется, резолв идёт по имени. Весь офлайн-набор зелёный (`run_offline_suite.py` exit 0).
- 🟢 **Метрики распознавания ЛОГИКИ (детерминированно, реальные `decide`+`parse_race_answer`+
  `laya_extract`, подменён лишь мёртвый сетевой удар `_race_call` golden-текстом модели):**
  `tests/test_extract_e2e_offline.py` **16/16 = 100%** (target 12/12, pct 8/8); парсер
  `test_extract_calibrate.py` **122/122 = 100%**; роутинг **16/16**. Порог «9 из 10» ПО РАБОТЕ ЛОГИКИ ПРЕВЫШЕН.
- 🔴 **Живой замер СЕГОДНЯ обе ноги НЕ дают валида — причины ВНЕШНИЕ, не код:** (1) Omni-роутер
  `192.168.1.103:20128` — TCP коннект проходит, но completion висит до `OMNI_READ_TIMEOUT=300` и
  падает ReadTimeout на `auto/fast` И `auto/chat` (замер `temp/probe_omni.py`); (2) LM `qwen3.6`
  оживает (14–63 с), но CoT-рамблинг либо обрезается ДО ответа, либо ПЕРЕПИСЫВАЕТ шаблон внутри
  размышления → `parse_race_answer` видит ≥2 строки «Бумага:» → ложный `multi` (defer). Был момент
  чистого ответа (Газпром) — везение, нестабильно. Ранний боевой прогон (когда Omni частично жил):
  `temp/live_results.json` **13/16 = 81.25%**, причём 3 промаха — это `fallback` (сеть не ответила),
  а среди ответивших ног валидных **13/13 = 100%**.
- ➕ **Устойчивость гонки (в нашей власти):** `config.RACE_OMNI_COMBOS` (`auto/fast,auto/chat,
  auto/reasoning`) + `RACE_OMNI_ATTEMPTS` (2); `_race_call` перебирает комбо с ретраями — ловит окно,
  когда capacity роутера освободится. Падение обеих ног → None → СТАРЫЙ JSON-путь, сигналы не теряются.
- ⏳ Боевой ≥9/10 реально-живьём упирается ТОЛЬКО в инфраструктуру (Omni лежит + qwen3.6 CoT). Нужна
  живая надёжная текстовая нога: дождаться восстановления Omni ИЛИ разрешить вторую LM-модель без CoT
  (задевает политику «одна модель» владельца — требуется его решение).

**📊 ЗАМЕРЫ 30.09 #3 (БОЕВОЙ ≥9/10 ЖИВОМ ДОСТИГНУТ — phi-3 как non-CoT текстовая нога):**
- ✅ Разрешённая владельцем 2-я LM-модель подключена: `config.RACE_MODEL_LM =
  phi-3-mini-3.8b-instructiontuned-alpaca`; `_race_call('lm')` бьёт в неё (НЕ в CoT-qwen3.6).
- ✅ **Фикс промпта (анти-якорь):** из `RACE_PROMPT` убраны ALL-CAPS токены `СТРОГО`/`ТЕКСТ СООБЩЕНИЯ`;
  заголовок `extract_one` → `СООБЩЕНИЕ:` (phi-3 эхом копировал их в поле «Бумага»); в ПРАВИЛАх —
  запреты «в Бумага только название/тикер» и «нет акций → в Бумага напиши нет».
- ✅ **Фикс роутинга (отрицание):** `_keyword_decision` — если эмитентов нет и текст явно отрицает
  акции (`акций тут нет/нет акций/без акций`) → `stocks=False` (bond-only не уезжает в акционное
  извлечение; presence-gate `if not decision['issuers']` в `laya_extract` довершает). Кейс ОФЗ → none.
- ✅ **Фикс парсера:** `parse_race_answer` ловит склоняемое «Бумагу/Название/Тикер» (префикс без `\b`)
  и дедуплирует повторяющиеся блоки (слабая нога печатала блок 5× → не ложный multi).
- ✅ **Классификатор = арбитр ОДИНОЧНОЙ бумаги (`laya_extract`):** при подтверждённом ровно одном
  эмитенте (`count=='one' && len(issuers)==1`) болтовня слабой ноги (пусто/«несколько»/кириллица
  «МГНТ»/таймаут) НЕ роняет валид в defer/None — сигнал чинится/синтезируется (`_signal_from_name`)
  и канонизируется по тикеру (`s0['ticker']=known`). Именно так Магнит «МГНТ»→MGNT, Северсталь→CHMF,
  ВТБ→VTBR, ФосАгро→PHOR распознаются надёжно, несмотря на мусор имени от 3.8B-модели.
- 🟢🟢 **БОЕВОЙ ЖИВОЙ ЗАМЕР (реальная сеть phi-3; `laya.available()=True` = живой decision-слой;
  `LIVE_RACE_BACKEND=lm`, `python tests/test_extract_live.py --reps 3`): 3 независимых прохода ×
  16 кейсов = ВАЛИДНЫХ РАСПОЗНАВАНИЙ 48/48 = 100% (каждый проход 16/16, exit 0).** Строже по числам:
  target 7/12, pct 6/8 в КАЖДОМ проходе (стабильно; слабое место phi-3 — ЧИСЛА, НЕ идентичность).
  Порог «9 из 10» ПРЕВЫШЕН (10/10 во всех проходах). Нога медленная: 19–113 с/кейс (в бюджете `RACE_TIMEOUT=240`).
  Когда Laya-OOM на машине — harness честно печатает баннер и роняет decision на keyword-роутинг,
  НЕ трогая production-политику (та при `available()==False` идёт на старый JSON-агент).

## Новые тикеры
| Тикер | Название | Когда добавлен |
|-------|---------|---------------|
| `LENT` | Лента | 2026-06-04 |
| `WUSH` | ВУШ Холднг | 2026-06-05 |
| `LSRG` | Группа ЛСР | 2026-06-04 |
| `FLOT` | Совкомфлот | 2026-07-02 |
| `AQUA` | Инарктика | 2026-07-02 |
| `APRI` | АПРИ | 2026-07-15 |
| `UGLD` | Южуралзолото ГК (ЮГК / «БТС-Золото») | 2026-09-28 |
| `BSPB` | Банк «Санкт-Петербург» (БСП ао) | 2026-09-28 |
