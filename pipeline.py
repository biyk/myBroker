"""Единая точка входа автономного пайплайна: Telegram/export → агенты → working.json → TARGETS.

Логика вынесена в пакеты lib/, здесь только разбор аргументов и порядок фаз.
Две фазы: ПРОИЗВОДСТВО (3 параллельных трека: сообщения, вложения, MOEX-префетч; пул
агентов; барьер join) и ФИНАЛ (последовательно: TARGETS, HTML купонов, интересные бонды,
список к продаже). Извлечение по варианту B: текст и каждое вложение — независимые
проходы, слияние комплементарных уровней на коммите (lib/working.commit).

Запуск:
    $env:PYTHONIOENCODING='utf-8'; python pipeline.py
    python pipeline.py --limit 2            # отладка: только 2 сообщения
    python pipeline.py --ids 1091309,1091552  # точечный перепрогон конкретных msg_id
    python pipeline.py --agents 2           # одновременно РАБОТАЮЩИХ агентов (нитей в пуле 3×, LM-вейтеры не считаются)
    python pipeline.py --model auto/tools    # модель OmniRouter для агента-извлекателя
    python pipeline.py --judge-model auto/tools   # модель судьи (по умолчанию тоже auto/tools, быстрый)
    python pipeline.py --backend lm         # текст на LM Studio (без OmniRouter)
    python pipeline.py --no-laya            # выключить Laya decision-слой и гонку (старый JSON-путь)
    python pipeline.py --stop-laya          # остановить Laya worker-процесс и выйти
    python pipeline.py --produce-only       # только фаза производства (агенты/вложения/MOEX) в working.json
    python pipeline.py --final-only         # только финал из накопленного working.json
    python pipeline.py --no-fetch           # без сети: отключить MOEX-трек
    python pipeline.py --source telegram     # источник принудительно
    python pipeline.py --prune-cache-only    # только почистить старый price_cache/
    python pipeline.py --dry-run --limit 5   # прогон ради ЛОГОВ: ничего не пишется
    python pipeline.py --dry-run --force --ids 1091308   # перепрогон вчерашнего сообщения
                                                       # и разобрать, что решили модели

Журнал прогона (по умолчанию включён): logs/run_<ts>.log — весь вывод дословно,
logs/run_<ts>.jsonl — структурированные события (решения, сырые ответы моделей,
вердикты судьи, defer/repair/падения). Разбор ретроспективы: python -m lib.replay
(runs | blame | decisions | show <msg_id> | tail). Отключить: LOG_ENABLED=0 в .env.

Распределение по серверам: распознавание картинок и PDF без текстового слоя —
LM Studio (строго последовательно, параллельное зрение роняет сервер), агент и судья —
OmniRouter. PDF с текстовым слоем читаются знаками и LM не трогают вовсе.

Перед каждым прогоном пайплайн удаляет из price_cache/ файлы не-сегодняшние
(TTL кэша = 1 день), чтобы вчерашние цены не путали при разборе: --keep-cache отключает.
"""
import os
import re
import sys
import argparse
import hashlib

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
os.chdir(ROOT)   # все пути в lib/ — абсолютные от корня проекта

from lib import config, llm, metrics, prices, runlog, sources, stages, working  # noqa: E402


def _h(s):
    """Короткая подпись промпта: изменил формулировку — в истории метрик это видно."""
    return hashlib.sha1((s or "").encode("utf-8")).hexdigest()[:8]


def _run_context(args):
    """Чем именно гоняли этот прогон. Пишется в logs/<stem>.run и в снимок метрик —
    без него два прогона в истории неотличимы, и «что стало лучше/хуже» проверить нельзя."""
    from lib import agent as _agent
    return {
        "source": args.source,
        "dry_run": bool(args.dry_run),
        "limit": args.limit or None,
        "ids": args.ids or None,
        "force": bool(args.force),
        "no_fetch": bool(args.no_fetch),
        "produce_only": bool(args.produce_only),
        "final_only": bool(args.final_only),
        "max_agents": config.MAX_AGENTS,
        "text_backend": config.TEXT_BACKEND,
        "agent_model": config.OMNI_MODEL if config.TEXT_BACKEND == "omni" else config.MODEL_PRIMARY,
        # 🔴 СУДЬЯ ТОЖЕ ПОД ПЕРЕКЛЮЧАТЕЛЕМ: в lm-режиме вердикт снимает LM Studio
        # (qwen3.6, reasoning=none), а не auto/tools — оставить в контексте роутеровскую
        # модель значит потом искать в истории «кто это решил», не найдя (замер 21.10).
        "judge_model": ((config.OMNI_JUDGE_MODEL or config.OMNI_MODEL)
                        if config.TEXT_BACKEND == "omni" else
                        f"{config.MODEL_PRIMARY} (reasoning={config.LM_REASONING_EFFORT or 'think'})"),
        "lm_reasoning_effort": config.LM_REASONING_EFFORT or "(как есть)",
        "judge_thinking": "off" if config.JUDGE_DISABLE_THINKING else "on",
        "vision_model": config.MODEL_PRIMARY,
        "laya_enabled": bool(config.LAYA_ENABLED),
        "laya_model": config.LAYA_MODEL,
        "race_model_lm": config.RACE_MODEL_LM,
        "race_model_omni": (config.RACE_MODEL_OMNI if config.TEXT_BACKEND == "omni"
                            else "(не используется: текст на LM Studio)"),
        "race_backend": config.RACE_BACKEND or "race",
        # 🔴 БЮДЖЕТОВ ФАЗ УЖЕ НЕТ, И ЭТО ДОЛЖНО БЫТЬ ВИДНО В ИСТОРИИ (решение владельца
        # 22.10): без строки в контексте прогона сравнение «до/после» молчит о том, что
        # судье и дроблению больше нечего обрывать по таймеру, и длинный прогон читается
        # как регресс скорости, а не как снятый ограничитель.
        "phase_budgets": (
            "выключены (=0): LM — единственный источник рассуждений (AGENTS.md 22.10)"
            if not (config.JUDGE_BUDGET_SEC or config.AGENT_BUDGET_SEC
                    or config.BONDS_BUDGET_SEC or config.MESSAGE_BUDGET_SEC)
            else ", ".join(f"{k}={getattr(config, k)}с" for k in
                           ("JUDGE_BUDGET_SEC", "AGENT_BUDGET_SEC",
                            "BONDS_BUDGET_SEC", "MESSAGE_BUDGET_SEC")
                           if getattr(config, k))),
        "process_budgets": (f"LM_TOTAL_BUDGET={config.LM_TOTAL_BUDGET}с, "
                            f"LM_QUEUE_TIMEOUT={config.LM_QUEUE_TIMEOUT}с"),
        "prompt_extract": _h(_agent.EXTRACT_PROMPT),
        "prompt_race": _h(_agent.RACE_PROMPT),
        "prompt_judge": _h(_agent.JUDGE_PROMPT),
        "prompt_bonds": _h(_agent.BONDS_PROMPT),
    }


def _install_dry_run():
    """Сухой прогон: модели работают полностью и оседают в logs/, но на диске ничего
    не меняется. Границы записи подменяются здесь, а не флагами в глубине lib/ —
    lib/ не должен знать про CLI-режимы.
    Что глушится: working.json (коммиты/defer/status), TARGETS (уровни и ценовые
    правила), кэш распознавания вложений (зрение снова гоняется живьём — его и хотим
    увидеть в логах). Не глушится: logs/ и temp/metrics.json (это и есть цель прогона)."""
    from lib import attachments, targets, working

    working.commit = lambda *a, **k: (0, 0)
    working.add_deferred = lambda *a, **k: False
    working.mark_signal_processed = lambda *a, **k: None
    targets.add_levels = lambda *a, **k: []
    targets.apply_price_rules = lambda *a, **k: {"swept": [], "closed": [],
                                                 "stops": [], "breached": []}
    attachments._save_cache = lambda *a, **k: None
    runlog.event("dry_run", note="запись в working.json/TARGETS/кэш вложений отключена")


def main():
    ap = argparse.ArgumentParser(description="Автономный пайплайн торговых сигналов")
    ap.add_argument("--source", choices=["auto", "export", "telegram"], default="auto")
    ap.add_argument("--produce-only", action="store_true",
                    help="только фаза производства (агенты/вложения/MOEX) без финала")
    ap.add_argument("--final-only", action="store_true",
                    help="только финал (таргеты/купоны/бонды/продажа) из накопленного working.json")
    ap.add_argument("--stage1-only", dest="produce_only", action="store_true",
                    help=argparse.SUPPRESS)   # алиас на --produce-only
    ap.add_argument("--stage2-only", dest="final_only", action="store_true",
                    help=argparse.SUPPRESS)   # алиас на --final-only
    ap.add_argument("--no-fetch", action="store_true",
                    help="отключить MOEX-трек (без сети: не греть кэш цен/купонов)")
    ap.add_argument("--limit", type=int, default=0, help="обработать первые N сообщений (отладка)")
    ap.add_argument("--ids", default="",
                    help="только эти msg_id через запятую — точечный перепрогон "
                         "(например после пересборки PDF текстовым слоем)")
    ap.add_argument("--force", action="store_true",
                    help="не смотреть на processed_msg_ids/deferred_msg_ids: перепрогонять "
                         "сообщение заново (обычно в паре с --dry-run, чтобы разобрать логи)")
    ap.add_argument("--keep-cache", action="store_true",
                    help="не чистить старый price_cache/ (по умолчанию чистится)")
    ap.add_argument("--prune-cache-only", action="store_true",
                    help="только удалить устаревший кэш цен и выйти")
    ap.add_argument("--prune-working", action="store_true",
                    help="только срез: убрать из working.json всё, чей msg_id не входит "
                         "в текущий вход export/ (переносит в working.archive.json) и выйти")
    ap.add_argument("--agents", type=int, default=0,
                    help="одновременно РАБОТАЮЩИХ агентов (LM-вейтеры не считаются; "
                         "нитей в пуле 3×) — переопределяет MAX_AGENTS")
    ap.add_argument("--model", default="", help="модель OmniRouter для агента-извлекателя")
    ap.add_argument("--judge-model", default="",
                    help="модель судьи (по умолчанию config.OMNI_JUDGE_MODEL)")
    ap.add_argument("--backend", choices=["omni", "lm"], default="",
                    help="где гонять текст: omni=OmniRouter, lm=LM Studio")
    ap.add_argument("--laya", dest="laya", action="store_true", default=None,
                    help="принудительно включить Laya decision-слой + гонку (по умолчанию вкл)")
    ap.add_argument("--no-laya", dest="laya", action="store_false",
                    help="выключить Laya/гонку: текст идёт на старый JSON-агент")
    ap.add_argument("--stop-laya", action="store_true",
                    help="остановить Laya worker-процесс и выйти")
    ap.add_argument("--dry-run", action="store_true",
                    help="прогон ради журнала: модели работают и пишутся в logs/, но "
                         "working.json, TARGETS и кэш вложений не меняются")
    ap.add_argument("--no-log", dest="log", action="store_false",
                    help="не поднимать журнал прогона (по умолчанию поднимается)")
    args = ap.parse_args()

    if args.laya is False:
        config.LAYA_ENABLED = False
    elif args.laya is True:
        config.LAYA_ENABLED = True

    # Laya живёт в отдельном .venv-laya worker-процессе; поднимаем лениво при первом
    # запросе. --stop-laya: убить worker и выйти (переиспользуется между запусками).
    if args.stop_laya:
        from lib import laya as _laya
        _laya.shutdown()
        print("Laya worker остановлен.", flush=True)
        return

    if args.agents:
        config.MAX_AGENTS = max(1, args.agents)
    if args.model:
        config.OMNI_MODEL = args.model
    if args.judge_model:
        config.OMNI_JUDGE_MODEL = args.judge_model
    if args.backend:
        config.TEXT_BACKEND = args.backend

    # ── ЖУРНАЛ ПРОГОНА: поднимаем до первого сетевого удара, чтобы в лог попало всё.
    # С этого момента print идёт и в консоль, и в logs/<stem>.log; события — в .jsonl.
    if not args.log:
        config.LOG_ENABLED = False
    ctx = _run_context(args)
    stem = runlog.start(context=ctx)
    metrics.set_context(**ctx)
    # 🔴 run_id для merge-политики working.commit: внутри одного запуска text/attach
    # ноги судятся консервативно (И), между запусками свежий судья перетирает флаг —
    # иначе judge_failed при мёртвом роутере становится пожизненным (случай FEES
    # msg 2916 14.10). Stem журнала подходит идеально: он уникален на запуск и виден
    # в логах рядом с каждым commit-событием.
    working.set_run_id(stem)
    if stem:
        print(f"[LOG] журнал прогона: {runlog.log_path()}\n"
              f"      события:      {runlog.jsonl_path()}", flush=True)
    else:
        print("[LOG] журналирование выключено (--no-log / LOG_ENABLED=0)", flush=True)
    if args.dry_run:
        _install_dry_run()
        print("🧪 DRY-RUN: модели работают и логируются, но working.json, TARGETS и\n"
              f"    кэш вложений НЕ меняются. Метрики прогона: {config.METRICS_FILE}",
              flush=True)

    if not args.keep_cache:
        removed = prices.prune_cache(keep_days=config.PRICE_CACHE_KEEP_DAYS)
        if args.prune_cache_only:
            print(f"Готово: удалено файлов {len(removed)}" if removed
                  else "Устаревшего кэша цен нет.", flush=True)
            return

    n = llm.ping()
    print(f"LM Studio (зрение, {config.LM_URL}): "
          f"{'OK, моделей=' + str(n) if n else 'НЕДОСТУПЕН — картинки и PDF без текстового слоя не распознаются'}", flush=True)
    if not n:
        metrics.inc("lm_unavailable_at_start")
    else:
        # 🔴 ПРОВЕРЯЕМ ЗАГРУЖЕННОСТЬ, А НЕ СПИСОК МОДЕЛЕЙ (замер 26.10,
        # logs/run_20261026_124308): ping() считает ДОСТУПНЫЕ модели и сказал
        # «OK, моделей=4», хотя в RAM не было ни одной — сервер отвечал, но каждый
        # потоковый запрос падал с «No models loaded», а JIT не поднимал модель. Теперь
        # до первого сообщения явно прогреваем RAM: ensure_lm_loaded() поднимает модель
        # не-стрим warm-up'ом (стрим на незагруженную модель JIT не гарантирует).
        loaded = llm.ensure_lm_loaded(config.MODEL_PRIMARY, thread_name="pre-flight")
        if not loaded:
            metrics.inc("lm_model_not_loaded_at_start")
            print(f"LM Studio: ⚠ модель '{config.MODEL_PRIMARY}' НЕ удалось поднять в RAM — "
                  "прогон будет ловить «No models loaded»; проверь, что LM Studio жив и "
                  "хватает RAM (AGENTS.md)", flush=True)

    if config.TEXT_BACKEND == "omni" and config.OMNI_KEY:
        # 🔴 ПРОБА completion'А, НЕ /models (замер 13.10, logs/run_20261013_123750):
        # GET /models отвечал, предпроверка печатала «OK», а каждый POST
        # /chat/completions молчал по OMNI_READ_TIMEOUT=300с — 28 минут прогона ушли на
        # 1 коммит из 10 сообщений. «Список моделей жив» ничего не гарантирует.
        ok, why = llm.probe_omni_completion()
        # Пробник мерит и СКОРОСТЬ: ответ дольше OMNI_SLOW_SEC — это не «роутер упал»,
        # а «роутер тихоходен» (замер 13.10: пробник за секунды при боевых вызовах по
        # 72–190с). Разводим эти два случая и в консоли, и в метриках: у них разное
        # лечение, а в журнале они выглядят одинаково — «текст не поехал на роутер».
        slow = bool(why) and "МЕДЛЕННЫЙ" in why
        status = f"OK, {why}" if ok else (
            ("МЕДЛЕННЫЙ" if slow else "НЕДОСТУПЕН") + " — текст уйдёт на LM Studio")
        print(f"OmniRouter (текст, {config.OMNI_BASE}): агент {config.OMNI_MODEL}, "
              f"судья {config.OMNI_JUDGE_MODEL} "
              f"(thinking {'выключен' if config.JUDGE_DISABLE_THINKING else 'включён'}): "
              f"{status}", flush=True)
        if not ok:
            metrics.inc("omni_unavailable_at_start")
            # Пинг уже знает, что роутер мёртв, — платить за него каждым текстовым
            # вызовом (OMNI_READ_TIMEOUT × попытки × ноги гонки) смысла нет: открываем
            # автомат досрочно. Через OMNI_BREAK_SEC (с эскалацией) короткая проба
            # проверит сама.
            extra = ""
            if slow:
                # Живой, но медленный — своя метрика, чтобы в `replay blame`
                # «мёртвый роутер» не смешивался с «роутером, который думает по минуте»:
                # лечение у них разное (первый поднимают, второго ищут по скорости).
                metrics.inc("omni_slow_at_start")
                extra = f" (порог медленности — {config.OMNI_SLOW_SEC}с)"
            elif llm.ping_omni():
                # Отдельная, самая противная сигнатура: каталог моделей отдаётся, а
                # генерация молчит — по ней отличают «роутер упал» от «роутер жив и
                # думает вечно».
                metrics.inc("omni_models_ok_completion_dead")
                extra = " (GET /models при этом отвечает — мёртв именно completion)"
            llm.omni_break(f"pre-flight: /chat/completions «{why}»{extra}")
    else:
        print(f"Текст: LM Studio {config.MODEL_PRIMARY} (OmniRouter выключен)"
              + (f", reasoning={config.LM_REASONING_EFFORT} — текст без хода мыслей, "
                 "иначе qwen3.6 обрывается по токенам до формата (AGENTS.md 21.10)"
                 if config.LM_REASONING_EFFORT else ", reasoning как есть"), flush=True)

    # 🔴 СНИМАЕМ ОГРАНИЧИТЕЛЬ ВРЕМЕНИ ФАЗ (решение владельца 22.10): LM Studio — единственный
    # источник рассуждений, поэтому судья/агент/облигации/дробление по умолчанию живут без
    # настенного бюджета. Процессная защита от ВИСЯЩЕГО сервера остаётся и печатается явно,
    # чтобы длинный прогон не читался как «нам нечего оборвать».
    print("Бюджеты фаз (судья/агент/облигации/дробление): "
          + ("ВЫКЛЮЧЕНЫ (=0) — ждём модель столько, сколько она думает; вернуть числом в .env"
             if not (config.JUDGE_BUDGET_SEC or config.AGENT_BUDGET_SEC
                     or config.BONDS_BUDGET_SEC or config.MESSAGE_BUDGET_SEC)
             else ", ".join(f"{k}={getattr(config, k)}с" for k in
                            ("JUDGE_BUDGET_SEC", "AGENT_BUDGET_SEC",
                             "BONDS_BUDGET_SEC", "MESSAGE_BUDGET_SEC")
                            if getattr(config, k)))
          + f" | защита процесса: LM_TOTAL_BUDGET={config.LM_TOTAL_BUDGET}с, "
            f"LM_QUEUE_TIMEOUT={config.LM_QUEUE_TIMEOUT}с", flush=True)

    # Laya decision-слой: предпрогрев worker'а (первый запуск качает чекпойнт с HF,
    # дальше — секунды на загрузку весов). При недоступности laya.available()==False и
    # текст автоматически пойдёт на старый JSON-путь (метрикa laya_unavailable_fallback).
    if config.LAYA_ENABLED:
        from lib import laya as _laya
        ok = _laya.available()
        print(f"Laya (decision-слой, {config.LAYA_MODEL}): "
              f"{'OK' if ok else 'НЕДОСТУПЕН — текст пойдёт на старый JSON-путь'}", flush=True)
    else:
        print("Laya: выключена (--no-laya / LAYA_ENABLED=0)", flush=True)

    # ── ФАЗА ПРОИЗВОДСТВА: три параллельных трека-производителя + пул агентов, барьер
    if not args.final_only:
        messages = []
        if args.source in ("auto", "export"):
            messages = sources.load_export_messages()
            if messages:
                print(f"Источник: EXPORT ({len(messages)} сообщений)", flush=True)
        if not messages and args.source in ("auto", "telegram"):
            messages = sources.load_telegram_messages()
            print(f"Источник: TELEGRAM ({len(messages)} сообщений)", flush=True)
        if not messages:
            print("Нет входных данных ни в export/, ни в Telegram.", flush=True)
        else:
            # 🔴 СРЕЗ ПО ВХОДУ (выбор заказчика 13.10, «после отработки очищаем от
            # старых данных»): из working.json уезжает всё, чей msg_id не входит в
            # текущий вход. Старые сигналы и облигации НЕ теряются — переносятся в
            # working.archive.json (дедуп по ключам; накапливается между запусками).
            # Без реза финал таскал за собой 400+ устаревших записей прошлых экспорта,
            # и TARGETS/купонки строились от накопленного мусора.
            current_ids = {m["id"] for m in messages}
            pinfo = working.prune_to(current_ids)
            if pinfo["sig_arch"] or pinfo["bond_arch"]:
                print(f"[working] срез по входу: сигналов оставлено {pinfo['sig_kept']}, "
                      f"в архив {pinfo['sig_arch']}; облигаций оставлено {pinfo['bond_kept']}, "
                      f"в архив {pinfo['bond_arch']}. Архив: {pinfo['archive_path']}", flush=True)
            else:
                print(f"[working] срез по входу: устаревших записей нет "
                      f"(сигналов {pinfo['sig_kept']}, облигаций {pinfo['bond_kept']}).", flush=True)
            if args.prune_working:
                print("\n🏁 Только срез working.json. Производство и финал пропущены "
                      "(--prune-working).", flush=True)
                metrics.print_summary()
                runlog.finish("prune_working")
                return
            if args.ids:
                want = {int(x) for x in re.split(r"[,;\s]+", args.ids) if x}
                messages = [m for m in messages if m["id"] in want]
                print(f"Точечный перепрогон msg_id {sorted(want)}: сообщений {len(messages)}", flush=True)
            if args.limit:
                messages = messages[:args.limit]
            stages.run_produce_phase(messages, no_fetch=args.no_fetch, force=args.force)

    if args.produce_only:
        print("\n🏁 Только производство. Финал пропущен (--produce-only). Состояние: working.json", flush=True)
        metrics.print_summary()
        runlog.finish("produce_only")
        return

    # ── ФАЗА ФИНАЛА: последовательно, все четыре вывода (после барьера производства)
    stages.run_final_phase()
    print("\n🏁 Пайплайн завершён. Состояние: working.json", flush=True)
    metrics.print_summary()
    if stem:
        print(f"🏁 Журнал: {runlog.log_path()}\n   События: {runlog.jsonl_path()}\n"
              f"   Разбор: python -m lib.replay runs | decisions | show <msg_id> | blame",
              flush=True)
    runlog.finish("ok")


if __name__ == "__main__":
    main()
