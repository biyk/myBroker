"""Единая точка входа автономного пайплайна: Telegram/export → агенты → working.json → TARGETS.

Логика вынесена в пакеты lib/, здесь только разбор аргументов и порядок стадий.
Прототип: приоритет — автономность и полнота, а не скорость.

Запуск:
    $env:PYTHONIOENCODING='utf-8'; python pipeline.py
    python pipeline.py --limit 2            # отладка: только 2 сообщения
    python pipeline.py --ids 1091309,1091552  # точечный перепрогон конкретных msg_id
    python pipeline.py --agents 2           # число потоков-агентов (по умолчанию из config/.env)
    python pipeline.py --model auto/tools    # модель OmniRouter для агента-извлекателя
    python pipeline.py --judge-model auto/best-reasoning   # модель судьи (по умолчанию auto/tools, быстрый)
    python pipeline.py --backend lm         # текст на LM Studio (без OmniRouter)
    python pipeline.py --stage1-only        # только агенты (наполнение working.json)
    python pipeline.py --stage2-only        # только разбор накопленных сигналов
    python pipeline.py --source telegram    # источник принудительно
    python pipeline.py --prune-cache-only   # только почистить старый price_cache/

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

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
os.chdir(ROOT)   # все пути в lib/ — абсолютные от корня проекта

from lib import config, llm, metrics, prices, sources, stages  # noqa: E402


def main():
    ap = argparse.ArgumentParser(description="Автономный пайплайн торговых сигналов")
    ap.add_argument("--source", choices=["auto", "export", "telegram"], default="auto")
    ap.add_argument("--stage1-only", action="store_true", help="только агенты по сообщениям")
    ap.add_argument("--stage2-only", action="store_true", help="только обработка working.json")
    ap.add_argument("--limit", type=int, default=0, help="обработать первые N сообщений (отладка)")
    ap.add_argument("--ids", default="",
                    help="только эти msg_id через запятую — точечный перепрогон "
                         "(например после пересборки PDF текстовым слоем)")
    ap.add_argument("--keep-cache", action="store_true",
                    help="не чистить старый price_cache/ (по умолчанию чистится)")
    ap.add_argument("--prune-cache-only", action="store_true",
                    help="только удалить устаревший кэш цен и выйти")
    ap.add_argument("--agents", type=int, default=0, help="потоков-агентов в STAGE 1 (переопределяет MAX_AGENTS)")
    ap.add_argument("--model", default="", help="модель OmniRouter для агента-извлекателя")
    ap.add_argument("--judge-model", default="",
                    help="модель судьи (по умолчанию config.OMNI_JUDGE_MODEL)")
    ap.add_argument("--backend", choices=["omni", "lm"], default="",
                    help="где гонять текст: omni=OmniRouter, lm=LM Studio")
    args = ap.parse_args()

    if args.agents:
        config.MAX_AGENTS = max(1, args.agents)
    if args.model:
        config.OMNI_MODEL = args.model
    if args.judge_model:
        config.OMNI_JUDGE_MODEL = args.judge_model
    if args.backend:
        config.TEXT_BACKEND = args.backend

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

    if config.TEXT_BACKEND == "omni" and config.OMNI_KEY:
        ok = llm.ping_omni()
        print(f"OmniRouter (текст, {config.OMNI_BASE}): агент {config.OMNI_MODEL}, "
              f"судья {config.OMNI_JUDGE_MODEL} "
              f"(thinking {'выключен' if config.JUDGE_DISABLE_THINKING else 'включён'}): "
              f"{'OK' if ok else 'НЕДОСТУПЕН — текст уйдёт на LM Studio'}", flush=True)
        if not ok:
            metrics.inc("omni_unavailable_at_start")
    else:
        print(f"Текст: LM Studio {config.MODEL_PRIMARY} (OmniRouter выключен)", flush=True)

    if not args.stage2_only:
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
            metrics.print_summary()
            return
        if args.ids:
            want = {int(x) for x in re.split(r"[,;\s]+", args.ids) if x}
            messages = [m for m in messages if m["id"] in want]
            print(f"Точечный перепрогон msg_id {sorted(want)}: сообщений {len(messages)}", flush=True)
        if args.limit:
            messages = messages[:args.limit]
        stages.run_agent_stage(messages)

    if args.stage1_only:
        metrics.print_summary()
        return

    stages.run_bonds_stage()      # 🔴 облигации первыми (правило AGENTS.md)
    stages.run_targets_stage()
    print("\n🏁 Пайплайн завершён. Состояние: working.json", flush=True)
    metrics.print_summary()


if __name__ == "__main__":
    main()
