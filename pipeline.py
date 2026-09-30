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
    python pipeline.py --agents 2           # одновременно РАБОТАЮЩИХ агентов (нитей в пуле 3×, LM-вејтеры не считаются)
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
    ap.add_argument("--keep-cache", action="store_true",
                    help="не чистить старый price_cache/ (по умолчанию чистится)")
    ap.add_argument("--prune-cache-only", action="store_true",
                    help="только удалить устаревший кэш цен и выйти")
    ap.add_argument("--agents", type=int, default=0,
                    help="одновременно РАБОТАЮЩИХ агентов (LM-вејтеры не считаются; "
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
            if args.ids:
                want = {int(x) for x in re.split(r"[,;\s]+", args.ids) if x}
                messages = [m for m in messages if m["id"] in want]
                print(f"Точечный перепрогон msg_id {sorted(want)}: сообщений {len(messages)}", flush=True)
            if args.limit:
                messages = messages[:args.limit]
            stages.run_produce_phase(messages, no_fetch=args.no_fetch)

    if args.produce_only:
        print("\n🏁 Только производство. Финал пропущен (--produce-only). Состояние: working.json", flush=True)
        metrics.print_summary()
        return

    # ── ФАЗА ФИНАЛА: последовательно, все четыре вывода (после барьера производства)
    stages.run_final_phase()
    print("\n🏁 Пайплайн завершён. Состояние: working.json", flush=True)
    metrics.print_summary()


if __name__ == "__main__":
    main()
