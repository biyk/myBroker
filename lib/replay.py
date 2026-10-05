"""Разбор журналов прогона: «что работает, а что ещё нет».

Читает то, что оставило логирование (lib/runlog): logs/<stem>.jsonl, logs/<stem>.run
и историю temp/metrics.json. Ничего не пишет и не чинит — только показывает.

Команды:
    python -m lib.replay runs                     # сводка по прогонам: чем гоняли и чем кончилось
    python -m lib.replay blame                    # что сломано: исходы, провалы, кто выиграл гонку
    python -m lib.replay blame --runs 3           # то же по последним трём прогонам
    python -m lib.replay decisions --outcome deferred_race_multi
    python -m lib.replay decisions --kind judge --corrections
    python -m lib.replay show 1091309             # вся цепочка событий одного сообщения
    python -m lib.replay show 1091309 --run run_20260930_161500
    python -m lib.replay tail                     # последние события текущего/последнего прогона

Фильтры: --run STEM (по умолчанию LATEST), --runs N (последних N прогонов),
--outcome ПОДСТРОКА, --kind ТИП, --limit N, --grep ПОДСТРОКА (по text/error/именам).
Тексты не обрезаем: показываем всё, что лежит в журнале.
"""
import argparse
import io
import json
import os
import sys
from collections import Counter, defaultdict

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lib import config, runlog  # noqa: E402


def _stdout_utf8():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")


def _stems(args):
    """Список разбираемых прогонов: явный --run, иначе последние --runs (или один).
    Пустой список — это НЕ ошибка: журналов ещё нет (exit 0 с подсказкой)."""
    if args.run:
        if not os.path.exists(os.path.join(config.LOG_DIR, args.run + ".jsonl")):
            avail = ", ".join(runlog.runs(5)) or "нет ни одного"
            print(f"Прогон {args.run} не найден. Доступные: {avail}")
            return []
        return [args.run]
    all_stems = runlog.runs()
    if not all_stems:
        return []
    return all_stems[:max(1, args.runs)]


def _events_for(stems):
    ev = []
    for s in stems:
        for rec in runlog.read_events(s):
            rec["_stem"] = s
            ev.append(rec)
    return ev


def _pick(recs, args):
    out = recs
    if args.kind:
        out = [r for r in out if r.get("kind") == args.kind]
    if args.outcome:
        out = [r for r in out if args.outcome in str(r.get("outcome", ""))]
    if args.corrections:
        out = [r for r in out if r.get("corrections")]
    if args.grep:
        needle = args.grep.lower()
        blob = [json.dumps(r, ensure_ascii=False) for r in out]
        out = [r for r, b in zip(out, blob) if needle in b.lower()]
    return out[:args.limit] if args.limit else out


# ------------------------------------------------------------------ runs
def cmd_runs(args):
    """Сводка прогонов из temp/metrics.json: чем гоняли и чем кончилось."""
    path = config.METRICS_FILE
    if not os.path.exists(path):
        print(f"{path} нет — метрики ещё не сохранялись (нужен хотя бы один прогон pipeline.py).")
        return 0
    data = json.load(open(path, encoding="utf-8"))
    runs = data.get("runs", [])[-args.runs:]
    print(f"Прогонов в истории: {len(data.get('runs', []))} (показаны последние {len(runs)})")
    print("=" * 100)
    keys = ("messages_done", "laya_decide_laya", "laya_decide_keyword", "race_runs",
            "race_win_lm36", "race_win_omni", "race_timeout", "race_no_answer",
            "laya_race_repair_single", "laya_race_fallback", "judge_calls",
            "judge_corrections_applied", "judge_failures", "messages_committed_unverified",
            "signals_committed", "bonds_committed", "tickers_unresolved",
            "target_levels_added", "messages_skipped_already_processed")
    for r in runs:
        ctx = r.get("context") or {}
        c = r.get("counters", {})
        print(f"\n▶ {r.get('run_started')}   {r.get('duration_sec')}с   "
              f"dry_run={ctx.get('dry_run')}   лог={_find_stem(r)}")
        print(f"  модели: агент={ctx.get('agent_model')} судья={ctx.get('judge_model')} "
              f"({ctx.get('judge_thinking')}) race[lm]={ctx.get('race_model_lm')} "
              f"[omni]={ctx.get('race_model_omni')} laya={ctx.get('laya_enabled')}")
        print(f"  промпты: extract={ctx.get('prompt_extract')} race={ctx.get('prompt_race')} "
              f"judge={ctx.get('prompt_judge')}")
        print("  " + "  ".join(f"{k}={c[k]}" for k in keys if k in c))
        jr = metrics_judge_ratio(c)
        if jr is not None:
            print(f"  судья перетёр: {jr:.0%} живых вызовов")
    print("\n" + "=" * 100)
    print("Логи событий: logs/<stem>.jsonl — подробности: python -m lib.replay blame|decisions|show")
    return 0


def _find_stem(run):
    """Подобрать stem журнала по времени старта прогона."""
    started = (run.get("run_started") or "")[:19]
    for s in runlog.runs():
        marker = runlog.read_run_marker(s)
        if (marker.get("started") or "")[:19] == started:
            return s
    return "—"


def metrics_judge_ratio(counters):
    calls = counters.get("judge_calls", 0)
    if not calls:
        return None
    return counters.get("judge_corrections_applied", 0) / calls


# ------------------------------------------------------------------ blame
OUTCOME_NOTES = {
    "ok": "✓ сигнал извлечён гонкой",
    "ok_repair_single": "🔧 гонка не дала формата — сингл восстановлен по классификатору",
    "ok_phantom_multi_dropped": "🔧 гонка крикнула «несколько» — фантом сброшен",
    "ok_ticker_canonized": "✓ тикер канонизирован классификатором",
    "deferred": "⏭ defer: decision-слой увидел несколько бумаг",
    "deferred_race_multi": "⏭ defer: «несколько» сказала гонка, классификатор не подтвердил сингл",
    "fallback_json": "⚠️ гонка провалилась без подтверждённого эмитента → старый JSON-агент",
    "no_laya": "⚠️ Laya недоступна → старый JSON-агент (race не гонялась)",
    "bonds_only": "✓ только облигации, акций нет",
    "noise_gate": "✓ шум-гейт: эмитент не назван → сигнала нет (галлюцинацию не плодим)",
    "empty": "✓ пусто",
    "split_parked": "⏭ атом отложен после дробления (2+ бумаг в одной неразделимой фразе)",
}


def cmd_blame(args):
    """Агрегат «что сломано»: исходы текстовой ветки, гонка по ногам, судья, падения."""
    stems = _stems(args)
    if not stems:
        print("Журналов нет (logs/ пуст) — сначала прогоните pipeline.py.")
        return 1 if args.run else 0
    ev = _events_for(stems)
    print(f"Разбор прогонов: {', '.join(stems)}   событий: {len(ev)}")
    print("=" * 100)

    laya = [r for r in ev if r.get("kind") == "laya_extract"]
    if laya:
        print("\nИсходы текстовой ветки (laya_extract):")
        for outcome, n in Counter(r.get("outcome") for r in laya).most_common():
            print(f"  {n:4}  {outcome:<26} {OUTCOME_NOTES.get(outcome, '')}")

    splits = [r for r in ev if r.get("kind") == "split"]
    if splits:
        n_seg = sum(r.get("n_segments", 0) or 0 for r in splits)
        n_res = sum(r.get("n_resolved", 0) or 0 for r in splits)
        n_park = sum(r.get("n_parked", 0) or 0 for r in splits)
        whole = sum(1 for r in splits if r.get("decision") == "parked_whole")
        print(f"\nДробление многобумажных (split): сообщений {len(splits)}, кусков {n_seg}, "
              f"разобрано {n_res}, припарковано атомов {n_park}, целиком {whole}")

    race = [r for r in ev if r.get("kind") in ("race_parse", "race_winner", "race_timeout",
                                               "race_no_answer")]
    if race:
        print("\nГонка:")
        parsed_ok = Counter((r.get("answer_backend") or r.get("backend"), bool(r.get("ok")))
                            for r in race if r.get("kind") == "race_parse")
        for (b, ok), n in sorted(parsed_ok.items()):
            print(f"  {n:4}  нога {b}: формат {'распознан ✓' if ok else 'НЕ распознан ✗'}")
        wins = Counter(r.get("backend") for r in race if r.get("kind") == "race_winner")
        for b, n in wins.most_common():
            print(f"  {n:4}  победила нога {b}")
        n_to = sum(1 for r in race if r.get("kind") == "race_timeout")
        n_none = sum(1 for r in race if r.get("kind") == "race_no_answer")
        if n_to:
            print(f"  {n_to:4}  ⏱ таймаут гонки (бюджет RACE_TIMEOUT)")
        if n_none:
            print(f"  {n_none:4}  ✗ ни одна нога не дала формата")

    judge = [r for r in ev if r.get("kind") == "judge"]
    if judge:
        corr = [r for r in judge if r.get("corrections")]
        live = [r for r in judge if r.get("source") == "live"]
        print(f"\nСудья: вердиктов {len(judge)} (живых {len(live)}), пертёр агента {len(corr)}")
        for r in corr[:args.limit or 10]:
            print(f"  msg {r.get('msg_id')}: " + "; ".join(r.get("diffs") or []))

    errs = _pick([r for r in ev if r.get("kind") == "error"], args)
    if errs:
        print(f"\nПадения (ошибки нитей/агентов): {len(errs)}")
        for r in errs:
            print(f"  msg {r.get('msg_id')} [{r.get('stage')}] {r.get('error')}")
            if r.get("traceback_txt"):
                print("    " + r["traceback_txt"].replace("\n", "\n    ").rstrip())

    unres = [r for r in ev if r.get("kind") == "target_skipped"]
    if unres:
        print("\nФинал: почему уровень НЕ лёг в TARGETS")
        for outcome, n in Counter(r.get("outcome") for r in unres).most_common():
            print(f"  {n:4}  {outcome}")
        for r in unres:
            if r.get("outcome") == "unresolved":
                print(f"    msg {r.get('msg_id')}: '{r.get('name')}' / код "
                      f"'{r.get('raw_ticker')}' — {r.get('reason')}")

    commits = [r for r in ev if r.get("kind") == "commit"]
    if commits:
        print("\nКоммиты по веткам:")
        for br, n in Counter(r.get("branch") for r in commits).most_common():
            print(f"  {n:4}  {br}")
        # defer/split_parked — НЕ провал: сообщение/атом припарковано в deferred_msg_ids,
        # вердикта судьи у него нет по построению. Смешивать его с verified=false нельзя.
        defer = [r for r in commits if r.get("outcome") in ("deferred", "split_parked")]
        decided = [r for r in commits if r.get("outcome") not in ("deferred", "split_parked")]
        if defer:
            print(f"  ⏭ отложено (defer, в TARGETS не идёт): {len(defer)} — "
                  f"msg_ids: {sorted({r.get('msg_id') for r in defer}, key=str)}")
        unv = [r for r in decided if not r.get("verified")]
        if unv:
            print(f"  ⚠️ непроверенных (verified=false): {len(unv)} — "
                  f"msg_ids: {[r.get('msg_id') for r in unv]}")
    return 0


# ------------------------------------------------------------------ decisions
def cmd_decisions(args):
    """Список сообщений с исходом (по умолчанию — события laya_extract и commit)."""
    stems = _stems(args)
    if not stems:
        print("Журналов нет — сначала прогоните pipeline.py.")
        return 1 if args.run else 0
    kinds = (args.kind,) if args.kind else ("laya_extract", "commit")
    recs = [r for r in _events_for(stems) if r.get("kind") in kinds]
    recs = _pick(recs, args)
    if not recs:
        print("Под фильтр ничего не попало.")
        return 0
    for r in recs:
        mid = r.get("msg_id")
        if r.get("kind") == "laya_extract":
            d = r.get("decision") or {}
            print(f"msg {mid}  {r.get('outcome'):<24} "
                  f"{OUTCOME_NOTES.get(r.get('outcome'), '')}")
            print(f"    решение[{d.get('source')}]: bonds={d.get('bonds')} "
                  f"stocks={d.get('stocks')} count={d.get('count')} issuers={d.get('issuers')} "
                  f"p(bonds)={d.get('bonds_p')} p(stocks)={d.get('stocks_p')}")
            if r.get("signals"):
                print(f"    сигналы: {json.dumps(r['signals'], ensure_ascii=False)}")
            if r.get("bonds"):
                print(f"    облигации: {json.dumps(r['bonds'], ensure_ascii=False)}")
            if r.get("defer_reason"):
                print(f"    причина: {r['defer_reason']}")
        else:
            print(f"msg {mid}  commit branch={r.get('branch')} verified={r.get('verified')} "
                  f"сигналов={r.get('n_signals')} облигаций={r.get('n_bonds')} "
                  f"{'⏭ ' + str(r.get('defer_reason')) if r.get('defer_reason') else ''}")
            if r.get("problems"):
                print(f"    problems: {r['problems']}")
        print("-" * 100)
    return 0


# ------------------------------------------------------------------ show
def cmd_show(args):
    """Вся цепочка событий одного msg_id: текст → решения → сырые ответы → судья → коммит."""
    stems = _stems(args) if (args.run or args.runs != 1) else (runlog.runs()[:20] or [])
    if not stems:
        print("Журналов нет — сначала прогоните pipeline.py.")
        return 1 if args.run else 0
    mid = int(args.msg_id) if str(args.msg_id).isdigit() else args.msg_id
    found = []
    for s in stems:
        for rec in runlog.read_events(s):
            if rec.get("msg_id") == mid or str(rec.get("msg_id")) == str(args.msg_id):
                rec["_stem"] = s
                found.append(rec)
    if not found:
        print(f"msg_id {args.msg_id}: в журналах ({', '.join(stems)}) событий нет — "
              f"сообщение не дошло до этой стадии или id неверный.")
        return 1
    print(f"msg_id {args.msg_id}: событий {len(found)}, прогонов "
          f"{len(set(r['_stem'] for r in found))}")
    for r in found:
        print("=" * 100)
        print(f"[{r['_stem']}] {r.get('ts')}  {r.get('thread')}  kind={r.get('kind')}  "
              f"pass={r.get('pass_kind')}")
        for k, v in r.items():
            if k in ("ts", "thread", "kind", "msg_id", "_stem", "pass_kind"):
                continue
            if isinstance(v, str) and "\n" in v:
                print(f"  {k}:")
                print("    " + v.replace("\n", "\n    ").rstrip())
            elif isinstance(v, (dict, list)):
                print(f"  {k}: {json.dumps(v, ensure_ascii=False, indent=2)}")
            else:
                print(f"  {k}: {v}")
    return 0


# ------------------------------------------------------------------ tail
def cmd_tail(args):
    """Последние события последнего прогона (быстрый взгляд «что сейчас происходит»)."""
    stems = runlog.runs()
    if not stems:
        print("Журналов нет (logs/ пуст) — сначала прогоните pipeline.py.")
        return 1 if args.run else 0
    stem = args.run or stems[0]
    if stem not in stems:
        print(f"Прогон {stem} не найден. Доступные: {', '.join(stems[:5])}")
        return 1
    ev = runlog.read_events(stem)
    print(f"{stem}: событий {len(ev)}, показаны последние {args.limit or 30}")
    for r in (ev[-(args.limit or 30):]):
        keep = {k: v for k, v in r.items()
                if k in ("ts", "kind", "msg_id", "outcome", "branch", "backend", "verified",
                         "n_signals", "n_bonds", "error", "reason", "defer_reason", "ok")}
        print("  " + "  ".join(f"{k}={v}" for k, v in keep.items()))
    return 0


def main(argv=None):
    _stdout_utf8()
    ap = argparse.ArgumentParser(description="Разбор журналов прогонов пайплайна")
    sub = ap.add_subparsers(dest="cmd")

    def common(p):
        p.add_argument("--run", default="", help="stem прогона (по умолчанию LATEST)")
        p.add_argument("--runs", type=int, default=1, help="разобрать последних N прогонов")
        p.add_argument("--outcome", default="", help="фильтр по исходу (подстрока)")
        p.add_argument("--kind", default="", help="фильтр по типу события")
        p.add_argument("--corrections", action="store_true", help="только правки судьи")
        p.add_argument("--grep", default="", help="подстрока в любом поле события")
        p.add_argument("--limit", type=int, default=0, help="ограничить вывод")
        return p

    common(sub.add_parser("runs", help="сводка прогонов из метрик"))
    common(sub.add_parser("blame", help="что сломано: исходы, гонка, судья, падения"))
    common(sub.add_parser("decisions", help="исходы по сообщениям"))
    p_show = common(sub.add_parser("show", help="вся цепочка событий одного msg_id"))
    p_show.add_argument("msg_id")
    p_show.set_defaults(runs=1)
    common(sub.add_parser("tail", help="последние события последнего прогона"))

    args = ap.parse_args(argv)
    if not args.cmd:
        ap.print_help()
        return 1
    # для blame/decisions без --run берём LATEST; show — наоборот, ищет msg_id по всем
    # сохранённым прогонам (цепочка сообщения могла лечь в предыдущий запуск)
    if not args.run and args.cmd in ("decisions", "blame") and args.runs == 1:
        args.run = runlog.latest_stem() or ""
    return {"runs": cmd_runs, "blame": cmd_blame, "decisions": cmd_decisions,
            "show": cmd_show, "tail": cmd_tail}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
