"""Стадии пайплайна: STAGE 1 (агент+судья по сообщениям), STAGE 2b (облигации), STAGE 2 (таргеты).
Порядок вызова: сначала bonds, потом акции (правило bond-check/AGENTS.md).
STAGE 1 работает в MAX_AGENTS потоков: текст уходит на OmniRouter (параллельно
можно), зрение — на LM Studio строго по очереди (лок внутри llm.llm_chat); PDF с
текстовым слоем до LM вообще не доходят."""
import os
import queue
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from .instruments import INSTRUMENT_MAP, in_portfolio
from . import (agent, attachments, config, fslock, llm, metrics, prices, runlog, targets,
               tickers, working)


# ---------------------------------------------------------------- helpers
def _attachment_text(msg):
    chunks = []
    for att in msg["attachments"]:
        if isinstance(att, tuple):          # telegram-источник: уже распознано в sources
            chunks.append(att[1])
            continue
        try:
            print(f"    [вложение] {os.path.basename(att)} ...", flush=True)
            text = attachments.parse_attachment(att, msg["text"][:500])
            kind = attachments.cached_kind(att)
            if kind == "text-layer":
                print(f"    [вложение] ✓ текстовый слой PDF, LM Studio не тронут ({len(text)} зн.)",
                      flush=True)
            elif kind == "vision":
                print(f"    [вложение] ✓ LM Studio ({len(text)} зн.)", flush=True)
            chunks.append(text)
        except Exception as e:
            print(f"    [вложение] ошибка разбора {os.path.basename(att)}: {e}", flush=True)
    return "\n\n".join(chunks)


def _resolve_ticker(sig):
    """Строгий резолв через lib/tickers: только справочник + алиасы + высокий порог
    похожести. Раньше find_ticker(порог 0.5) превращал «ЮГК (БТС-Золото)» в SMLT."""
    return tickers.resolve_verbose(sig.get("name") or "", sig.get("ticker") or "")


def _num(value, what, sid):
    """Число-or-None. Модель приносит `stop: '94.8-95.6'` и `dividend: {'min': 7.9,...}`;
    STAGE 2 делал из них float(...) и падал на полуслове. Здесь мусор становится None."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        s = value.strip().replace("\u00a0", "").replace(" ", "").replace(",", ".")
        try:
            return float(s)
        except ValueError:
            pass
    metrics.inc("signals_bad_numbers")
    print(f"      [{sid}] {what}={value!r} — не число, уровня из этого не будет", flush=True)
    return None


def _direction(sig, sid):
    d = (sig.get("direction") or "").strip().lower()
    if d in ("long", "short"):
        return d
    metrics.inc("signals_direction_unknown")
    print(f"      [{sid}] direction={d!r} — вне схемы (бывало только long/short), считаю long",
          flush=True)
    return "long"


def _horizon_days(horizon):
    if not horizon:
        return 365
    h = str(horizon).lower()
    m = re.search(r"(\d+)\s*недел", h)
    if m:
        return int(m.group(1)) * 7
    m = re.search(r"(\d+)\s*мес", h)
    if m:
        return int(m.group(1)) * 30
    if "год" in h:
        return 365
    return 365


def _dates(msg_date, horizon):
    try:
        base = datetime.strptime(msg_date, "%Y-%m-%d").date()
    except Exception:
        base = date.today()
    start = base - timedelta(days=1) if base == date.today() else base
    end = base + timedelta(days=_horizon_days(horizon))
    flag = "  ⚠️ ИДЕЯ ПРОСРОЧЕНА!" if end < date.today() else ""
    return start.strftime("%Y%m%d"), end.strftime("%Y%m%d"), flag


def _plate(name, ticker, target, stop, price, mdate, in_pf, added, flag, how=""):
    print("  " + "=" * 50)
    print(f"    Инструмент: {name} ({ticker})")
    print(f"    Таргет: {target if target is not None else '— нет в источнике'}₽   "
          f"СтопЛосс: {stop if stop is not None else '— нет в источнике'}₽")
    if how:
        print(f"    Откуда: {how}")
    print(f"    Дата сообщения: {mdate}   Текущая цена: {price}₽")
    print(f"    Статус портфеля: {'В ПОРТФЕЛЕ ✓' if in_pf else 'ОТСУТСТВУЕТ (?)'}{flag}")
    print(f"    TARGETS обновлён: {'да, добавлено ' + str(len(added)) + ' ур.' if added else 'без изменений (дубли)'}")
    print("  " + "=" * 50, flush=True)


# ---------------------------------------------------------------- STAGE 1
def _process_message(idx, total, msg):
    """Одно сообщение целиком: вложение -> (laya/race для текста | JSON-агент) ->
    судья -> коммит. Возвращает 'done'|'skip'|'fail'."""
    runlog.set_ctx(msg_id=msg["id"], pass_kind="text+attach")
    print(f"[{idx}/{total}] msg_id={msg['id']} ({msg['date']})", flush=True)
    runlog.event("message_start", idx=idx, total=total, date=msg.get("date"),
                 source=msg.get("source"), n_attachments=len(msg.get("attachments") or []),
                 text=msg["text"])
    try:
        att_text = _attachment_text(msg) if msg["attachments"] else ""
        combined = (msg["text"] + "\n\n" + att_text).strip()
        if not combined:
            runlog.event("message_end", outcome="skip", reason="пустой текст без вложений")
            return "skip"
        # единая точка laya/race-ветки + судьи + коммита (_extract_judge_commit)
        final = _extract_judge_commit(msg, msg["text"], att_text)
        nsig = len((final or {}).get("signals", []))
        nbond = len((final or {}).get("bonds", []))
        print(f"    ✓ сигналов={nsig} облигаций={nbond}", flush=True)
        runlog.event("message_end", outcome="done", n_signals=nsig, n_bonds=nbond)
        return "done"
    except Exception as e:
        metrics.inc("messages_failed")
        print(f"    ✗ msg_id={msg['id']}: агент/судья не справились — {e}", flush=True)
        runlog.error(msg_id=msg["id"], exc=e, outcome="fail",
                     stage="agent+judge")
        return "fail"


def run_agent_stage(messages):
    backend = (f"OmniRouter {config.OMNI_MODEL}" if config.TEXT_BACKEND == "omni"
               else f"LM Studio {config.MODEL_PRIMARY}")
    print(f"\n=== STAGE 1: агенты по {len(messages)} сообщениям, "
          f"потоков={config.MAX_AGENTS}, текст→{backend}, зрение→LM Studio ===", flush=True)
    with metrics.span("stage1"):
        counts = {"done": 0, "skip": 0, "fail": 0}
        todo = []
        for msg in messages:
            if working.is_processed(msg["id"]) or working.is_deferred(msg["id"]):
                # отложенные («несколько бумаг») не переигрывать каждый прогон: они
                # parked в deferred_msg_ids до другого модели/алгоритма
                metrics.inc("messages_skipped_already_processed")
                counts["skip"] += 1
            else:
                todo.append(msg)
        workers = max(1, min(config.MAX_AGENTS, len(todo)))
        if workers == 1:
            for i, msg in enumerate(todo, 1):
                counts[_process_message(i, len(todo), msg)] += 1
        else:
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="agent") as ex:
                futures = [ex.submit(_process_message, i, len(todo), msg)
                           for i, msg in enumerate(todo, 1)]
                for fut in as_completed(futures):
                    try:
                        counts[fut.result()] += 1
                    except Exception as e:
                        metrics.inc("messages_failed")
                        counts["fail"] += 1
                        print(f"    ✗ поток агента упал: {type(e).__name__}: {e}", flush=True)
        metrics.inc("messages_done", counts["done"])
        metrics.inc("messages_skipped", counts["skip"])
        done, skip, fail = counts["done"], counts["skip"], counts["fail"]
    print(f"STAGE 1 готово: обработано={done} пропущено(кэш)={skip} ошибок={fail}", flush=True)


# ---------------------------------------------------------------- ПРОИЗВОДСТВО (параллельные треки)
_STOP = object()          # общий sentinel «очередь закрыта»

# Слоты активных агентов: MAX_AGENTS — это одновременно РАБОТАЮЩИХ (Omni/HTTP),
# а не ждущих очереди на LM Studio. llm_chat перед блокирующим _lm_lock.acquire()
# дёргает _release_slot_for_lm() — нить отдаёт слот, и другая нить из пула
# может поднять след. задачу и уйти на Omni. После LM вызывается
# _acquire_slot_after_lm() — вернувшийся ждёт, пока для него освободится слот.
_work_slots: threading.Semaphore | None = None
_work_holding = threading.local()


def _reset_work_slots(n):
    """Инициализировать семафор на n активных слотов и зарегистрировать хуки llm."""
    global _work_slots
    _work_slots = threading.Semaphore(max(1, n))
    llm.set_lm_wait_hooks(_release_slot_for_lm, _acquire_slot_after_lm)


def _worker_slot_acquire():
    if _work_slots is not None and not getattr(_work_holding, "val", False):
        _work_slots.acquire()
        _work_holding.val = True


def _worker_slot_release():
    if _work_slots is not None and getattr(_work_holding, "val", False):
        _work_slots.release()
        _work_holding.val = False


def _release_slot_for_lm():
    """Хук перед блокирующим _lm_lock.acquire(): отдать слот активного агента.
    Для нитей, слот не держивающих (_attach_worker, ручные вызовы) — no-op."""
    _worker_slot_release()


def _acquire_slot_after_lm():
    """Хук после _lm_lock: если освобождали — встать в очередь за слотом обратно."""
    _worker_slot_acquire()


class _ProduceState:
    """Потокобезопасный учёт завершённых сообщений: вариант B делает по msg_id два
    прохода (текст + вложение), но messages_done должен считаться по сообщениям, а не
    по задачам, иначе метрика раздувается вдвое."""

    def __init__(self):
        self._lock = threading.Lock()
        self._done_ids = set()
        self.done = 0
        self.fail = 0

    def mark_done(self, msg_id):
        with self._lock:
            if msg_id in self._done_ids:
                return
            self._done_ids.add(msg_id)
            self.done += 1

    def mark_fail(self):
        with self._lock:
            self.fail += 1


def _judge_commit_extraction(msg, seg_text, extraction, attachment_text, branch):
    """Судья (если есть что проверять) + коммит ОДНОГО извлечения под реальным msg_id.
    Пустое извлечение — судью не гоняем (дорог и не о чём). extraction=None → старый
    JSON-агент на seg_text. Возвращает финальное извлечение (по тикерам MOEX-трек греет
    кэш цен)."""
    import time as _time
    thread_name = threading.current_thread().name
    t0 = _time.perf_counter()
    print(f"      [judge_commit] {thread_name} msg_id={msg['id']} branch={branch} extraction={'есть' if extraction is not None else 'None'} attachment={'есть' if attachment_text else 'нет'}", flush=True)
    if extraction is None:
        print(f"      [judge_commit] {thread_name} → extract_signals (старый JSON-агент) ...", flush=True)
        t_ext = _time.perf_counter()
        extraction = agent.extract_signals(msg["id"], seg_text, attachment_text)
        dt_ext = _time.perf_counter() - t_ext
        print(f"      [judge_commit] {thread_name} ← extract_signals готов за {dt_ext:.1f}с: signals={len(extraction.get('signals') or [])} bonds={len(extraction.get('bonds') or [])}", flush=True)
    empty = not extraction.get("signals") and not extraction.get("bonds")
    if empty:
        # судья дорог и на «тут ничего нет» не думает: проверять нечего
        metrics.inc("judge_skipped_empty")
        verified, final, problems = True, extraction, []
        runlog.event("judge_skipped", reason="извлечение пустое — проверять нечего")
    else:
        print(f"      [judge_commit] {thread_name} → judge_extraction ...", flush=True)
        t_judge = _time.perf_counter()
        verified, final, problems = agent.judge_extraction(
            seg_text, attachment_text, extraction)
        dt_judge = _time.perf_counter() - t_judge
        print(f"      [judge_commit] {thread_name} ← judge_extraction готов за {dt_judge:.1f}с verified={verified}", flush=True)
    n_sig = len(final.get("signals") or [])
    n_bond = len(final.get("bonds") or [])
    working.commit(msg["id"], msg["date"], final, msg["source"], verified)
    runlog.event("commit", branch=branch, verified=bool(verified), problems=problems,
                 n_signals=n_sig, n_bonds=n_bond, empty=bool(empty),
                 extraction=final, committed=True)
    for p in problems:
        print(f"      [{msg['id']}][судья] {p}", flush=True)
    if not verified:
        metrics.inc("messages_committed_unverified")
    dt_total = _time.perf_counter() - t0
    print(f"      [judge_commit] {thread_name} msg_id={msg['id']} всего за {dt_total:.1f}с", flush=True)
    return final


def _park_atom(msg, seg):
    """Неразделимый атом (в одной фразе 2+ бумаг) → паркуем с составным id
    {msg_id}:{абзац}:{строка} вместо числового msg_id: адресно, чтобы будущий алгоритм
    дошёл ровно до него (текст атома храним рядом)."""
    p, l = seg.get("seg") or (0, 0)
    comp = f"{msg['id']}:{p}:{l}"
    working.add_deferred(comp, "не разделилось: несколько бумаг в одной фразе",
                         msg["date"], text=seg.get("text", ""))
    print(f"      [{comp}] ⏭ атом отложен: несколько бумаг", flush=True)
    runlog.event("commit", branch="laya_race", outcome="split_parked", seg_id=comp,
                 seg_text=seg.get("text", ""), committed=False)


def _extract_judge_commit(msg, message_text, attachment_text):
    """Один проход извлечения (текст ИЛИ вложение): агент -> судья -> коммит.
    Возвращает финальное извлечение (по тикерам из него MOEX-трек греет кэш цен).
    Для ЧИСТОГО ТЕКСТА включена laya/race ветка; при «нескольких бумагах» текст дробится
    на абзацы→строки (agent.split_and_extract), и каждый делимый кусок идёт своим точным
    путём — судья и коммит на каждый кусок. Неразделимый атом паркуется по составному id
    {msg_id}:{абзац}:{строка}. Провал race на куске → старый JSON-агент на этот кусок.

    На выходе пишет событие `commit` (по одному на закоммиченный кусок) — единица
    ретроспективы по msg_id."""
    combined = (message_text + "\n\n" + attachment_text).strip()
    if not combined:
        return None
    runlog.set_ctx(msg_id=msg["id"], pass_kind="attach" if attachment_text else "text")
    with metrics.span("message_total"):
        # Вложение или laya/race выключена → старый JSON-агент на весь текст (как раньше).
        if attachment_text or not agent.laya_race_enabled():
            return _judge_commit_extraction(msg, message_text, None, attachment_text, "json_agent")
        # Чистый текст: laya/race, при «нескольких бумагах» — дробление на куски.
        segments = agent.split_and_extract(message_text)
        # Одиночный случай (сообщение не резалось) — ровно прежний путь, ноль регресса.
        if len(segments) == 1 and segments[0].get("seg") is None:
            res = segments[0]["result"]
            if res == "deferred":
                working.add_deferred(msg["id"], "laya: несколько бумаг", msg["date"],
                                     text=message_text)
                print(f"      [{msg['id']}] ⏭ отложено: несколько бумаг", flush=True)
                runlog.event("commit", branch="laya_race", outcome="deferred",
                             defer_reason="laya: несколько бумаг", committed=False)
                return None
            return _judge_commit_extraction(msg, message_text, res, "", "laya_race")
        # Несколько кусков: судья и коммит на каждый; для MOEX-трека агрегируем сигналы.
        merged = {"signals": [], "bonds": []}
        parked = 0
        for seg in segments:
            if seg["result"] == "deferred":
                _park_atom(msg, seg)
                parked += 1
                continue
            final = _judge_commit_extraction(msg, seg["text"], seg["result"], "",
                                             "laya_race_split")
            if final:
                merged["signals"].extend(final.get("signals") or [])
                merged["bonds"].extend(final.get("bonds") or [])
        # Ничего не закоммитили, но что-то припарковано → паркуем и целое по числовому id,
        # чтобы следующий прогон не дробил его заново (is_deferred по msg_id).
        if not (merged["signals"] or merged["bonds"]) and parked:
            working.add_deferred(msg["id"], "laya: несколько бумаг (после дробления)",
                                 msg["date"], text=message_text)
            return None
        return merged if (merged["signals"] or merged["bonds"]) else None


def _agent_worker(agent_q, ticker_q, moex_enabled, state):
    """Воркер пула агентов: текст на OmniRouter идёт параллельно (в пределах
    MAX_AGENTS активных слотов), зрение уже сериализовано _lm_lock в llm. Если
    Omni падает и текст уходит на LM — нить освобождает свой слот активного
    агента и встаёт в очередь на LM; в это время слот занимает другая нить."""
    import time as _time
    thread_name = threading.current_thread().name
    while True:
        t_get = _time.perf_counter()
        task = agent_q.get()
        dt_get = _time.perf_counter() - t_get
        if task is _STOP:
            print(f"      [agent_worker] {thread_name} получил _STOP (ждал {dt_get:.1f}с) → выход", flush=True)
            break
        print(f"      [agent_worker] {thread_name} получил задачу (kind={task['kind']}, msg_id={task['msg']['id']}) после ожидания {dt_get:.1f}с", flush=True)
        _worker_slot_acquire()
        msg = task["msg"]
        runlog.set_ctx(msg_id=msg["id"], pass_kind=task["kind"])
        try:
            t_work = _time.perf_counter()
            try:
                if task["kind"] == "text":
                    final = _extract_judge_commit(msg, msg["text"], "")
                else:
                    final = _extract_judge_commit(msg, msg["text"], task["recognized"])
                dt_work = _time.perf_counter() - t_work
                print(f"      [agent_worker] {thread_name} msg_id={msg['id']} готово за {dt_work:.1f}с", flush=True)
                state.mark_done(msg["id"])
                if moex_enabled and final:
                    for sig in final.get("signals", []):
                        t, _reason = _resolve_ticker(sig)
                        if t:
                            ticker_q.put(t)
            except Exception as e:
                state.mark_fail()
                metrics.inc("messages_failed")
                print(f"    ✗ msg_id={msg['id']} ({task['kind']}): {type(e).__name__}: {e}", flush=True)
                runlog.error(msg_id=msg["id"], exc=e, pass_kind=task["kind"],
                             stage="agent_worker")
        finally:
            _worker_slot_release()


def _attach_worker(attach_q, agent_q, n_agents):
    """Трек 2: одна нить разбора вложений. Зрение сериализовано _lm_lock внутри llm,
    PDF с текстовым слоем LM не трогает. Готовые тексты кладёт в очередь агентов."""
    import time as _time
    thread_name = threading.current_thread().name
    while True:
        t_get = _time.perf_counter()
        print(f"      [attach_worker] {thread_name} ждёт задачу из attach_q ...", flush=True)
        item = attach_q.get()
        dt_get = _time.perf_counter() - t_get
        if item is _STOP:
            print(f"      [attach_worker] {thread_name} получил _STOP (ждал {dt_get:.1f}с) → закрываю agent_q", flush=True)
            break
        print(f"      [attach_worker] {thread_name} получил задачу после ожидания {dt_get:.1f}с", flush=True)
        msg, att = item
        label = att[0] if isinstance(att, tuple) else os.path.basename(att)
        runlog.set_ctx(msg_id=msg["id"], pass_kind="attach", attachment=label)
        try:
            t_parse = _time.perf_counter()
            if isinstance(att, tuple):      # telegram-источник: уже распознано в sources
                recognized = att[1]
                kind = "telegram"
            else:
                print(f"    [вложение] {label} ...", flush=True)
                recognized = attachments.parse_attachment(att, msg["text"][:500])
                kind = attachments.cached_kind(att)
            dt_parse = _time.perf_counter() - t_parse
            if kind == "vision":
                metrics.inc("vision_parses")
            else:
                metrics.inc("attachment_ready")
            print(f"    [вложение] ✓ {label} ({len(recognized)} зн.) за {dt_parse:.1f}с", flush=True)
            runlog.event("attach_parsed", parse_kind=kind, chars=len(recognized),
                         text=recognized)
            agent_q.put({"kind": "attach", "msg": msg, "att": att, "recognized": recognized})
        except Exception as e:
            metrics.inc("attachment_failures")
            print(f"    [вложение] ошибка разбора {label}: {e}", flush=True)
            runlog.error(msg_id=msg["id"], exc=e, stage="attach", attachment=label)
    # трек 1 кладёт _STOP в attach_q последним (после всех текстовых задач), значит
    # все attach-задачи уже перешли в agent_q -> теперь можно закрывать очередь агентов
    for i in range(n_agents):
        print(f"      [attach_worker] {thread_name} кладёт _STOP #{i+1}/{n_agents} в agent_q", flush=True)
        agent_q.put(_STOP)


def _warm_bond_cache():
    """Прогрев кэша купонов по bonds.txt через функции lib.bond_coupons (без сети,
    если свежий). Вызывается только из MOEX-нити, поэтому сети параллельно нет."""
    from lib import bond_coupons as bc
    bond_map = bc.load_bond_map()
    cache = bc.load_coupon_cache()
    touched = 0
    for name, _pos in bc.parse_bonds_txt():
        secid = bc.find_secid(name, bond_map)
        if secid and bc.fetch_bond_coupon(secid, cache):
            touched += 1
    bc.save_coupon_cache(cache)
    metrics.inc("bond_cache_warmed", touched)


def _moex_prefetch_worker(ticker_q):
    """Трек 3: ЕДИНСТВЕННЫЙ сетевой потребитель MOEX. Греет кэш купонов, затем берёт
    тикеры из ticker_q и прогревает price_cache строго последовательно с PRICE_PAUSE.
    Один потребитель => нет параллельных запросов => нет бана."""
    import time as _time
    from lib.moex.price_cache import get_cached_price
    thread_name = threading.current_thread().name
    try:
        _warm_bond_cache()
    except Exception as e:
        metrics.inc("moex_warm_failures")
        print(f"  [MOEX] прогрев купонов не удался: {e}", flush=True)
    fetched_prev = False
    seen = set()
    while True:
        t_get = _time.perf_counter()
        print(f"      [moex] {thread_name} ждёт тикер из ticker_q ...", flush=True)
        ticker = ticker_q.get()
        dt_get = _time.perf_counter() - t_get
        if ticker is _STOP:
            print(f"      [moex] {thread_name} получил _STOP (ждал {dt_get:.1f}с) → выход", flush=True)
            break
        print(f"      [moex] {thread_name} получил тикер {ticker} после ожидания {dt_get:.1f}с", flush=True)
        if not ticker or ticker in seen:
            continue
        seen.add(ticker)
        if get_cached_price(ticker) is not None:
            print(f"      [moex] {ticker} уже в кэше — пропускаю", flush=True)
            continue                        # уже в кэше — сети нет, пауза не нужна
        if fetched_prev:
            print(f"      [moex] пауза {config.PRICE_PAUSE}с перед запросом {ticker}", flush=True)
            time.sleep(config.PRICE_PAUSE)   # между ЖИВЫМИ запросами, бан недопустим
        t_fetch = _time.perf_counter()
        try:
            prices.fetch_price(ticker)
            dt_fetch = _time.perf_counter() - t_fetch
            runlog.vprint(f"  [MOEX] префетч {ticker} ✓ за {dt_fetch:.1f}с")
        except Exception as e:
            dt_fetch = _time.perf_counter() - t_fetch
            metrics.inc("moex_prefetch_failures")
            print(f"  [MOEX] префетч {ticker}: {e} (за {dt_fetch:.1f}с)", flush=True)
            runlog.event("moex_prefetch_error", ticker=ticker, error=str(e))
        fetched_prev = True


def run_produce_phase(messages, no_fetch=False, force=False):
    """Три параллельных трека-производителя + пул агентов, барьер join в конце.
    (1) сообщения -> текстовые задачи; (2) вложения -> разбор -> задачи агентам;
    (3) MOEX-префетч цен/купонов (один сетевой потребитель). Извлечение по варианту B:
    текст и каждое вложение — независимые проходы, слияние на коммите.
    force=True — не смотреть на processed_msg_ids/deferred_msg_ids: точечный перепрогон,
    чтобы увидеть в журнале, что сейчас решает модель (обычно в паре с --dry-run)."""
    print(f"\n{'='*60}", flush=True)
    print(f"=== ФАЗА ПРОИЗВОДСТВА: старт ===", flush=True)
    print(f"{'='*60}", flush=True)
    backend = (f"OmniRouter {config.OMNI_MODEL}" if config.TEXT_BACKEND == "omni"
               else f"LM Studio {config.MODEL_PRIMARY}")
    print(f"\n=== ПРОИЗВОДСТВО: {len(messages)} сообщений, активных агентов={config.MAX_AGENTS} "
          f"(нитей в пуле втрое больше: LM-вейтеры не считаются), текст→{backend}, "
          f"зрение→LM Studio (сериализовано, одна модель {config.MODEL_PRIMARY}), MOEX→"
          f"{'выключен (--no-fetch)' if no_fetch else 'префетч'} ===\n", flush=True)
    todo = []
    for msg in messages:
        if not force and (working.is_processed(msg["id"]) or working.is_deferred(msg["id"])):
            metrics.inc("messages_skipped_already_processed")
            runlog.event("message_skipped", msg_id=msg["id"],
                         reason="уже в processed_msg_ids/deferred_msg_ids (working.json)")
        else:
            todo.append(msg)
    runlog.event("produce_plan", messages_total=len(messages), todo=len(todo),
                 skipped=len(messages) - len(todo), active_agents=config.MAX_AGENTS,
                 moex=(not no_fetch), text_backend=config.TEXT_BACKEND,
                 force=bool(force), laya_enabled=bool(config.LAYA_ENABLED))

    agent_q = queue.Queue()
    attach_q = queue.Queue()
    ticker_q = queue.Queue()
    state = _ProduceState()
    moex_enabled = (not no_fetch) and bool(todo)

    moex_thread = None
    if moex_enabled:
        moex_thread = threading.Thread(target=_moex_prefetch_worker, args=(ticker_q,),
                                       name="moex", daemon=True)
        moex_thread.start()

    _reset_work_slots(config.MAX_AGENTS)
    # В пуле втрое больше нитей, чем активных слотов: LM-вейтеры не должны
    # съедать возможность работать у других. MAX_AGENTS=2 → 6 нитей, 2 активных.
    n_active = max(1, config.MAX_AGENTS)
    n_pool = max(1, min(3 * n_active, len(todo))) if todo else 1

    agent_threads = [threading.Thread(target=_agent_worker,
                                      args=(agent_q, ticker_q, moex_enabled, state),
                                      name=f"agent{i}", daemon=True)
                     for i in range(n_pool)]
    for t in agent_threads:
        t.start()

    attach_thread = threading.Thread(target=_attach_worker,
                                     args=(attach_q, agent_q, n_pool),
                                     name="attach", daemon=True)
    attach_thread.start()

    # трек 1 — в этой нити: выдаём текстовые задачи и задачи разбора вложений
    with metrics.span("produce"):
        for idx, msg in enumerate(todo, 1):
            print(f"\n>>> Сообщение {idx}/{len(todo)}: msg_id={msg['id']} ({len(msg.get('attachments') or [])} вложений) <<<", flush=True)
            # чем именно кормим модель: полный текст сообщения в журнал (без обрезки).
            # Без него вопрос «почему агент решил именно так» неразрешим ретроспективно
            runlog.event("message_start", idx=idx, total=len(todo), msg_id=msg["id"],
                         date=msg.get("date"), source=msg.get("source"),
                         n_attachments=len(msg.get("attachments") or []), text=msg["text"])
            if msg["text"].strip():
                print(f"      → текст в agent_q", flush=True)
                agent_q.put({"kind": "text", "msg": msg})
            for att in msg.get("attachments", []):
                att_name = att[0] if isinstance(att, tuple) else os.path.basename(att)
                print(f"      → вложение {att_name} в attach_q", flush=True)
                attach_q.put((msg, att))
        print(f"\n      [produce] все задачи выданы: {len(todo)} сообщений, {sum(len(m.get('attachments') or []) for m in todo)} вложений → attach_q", flush=True)
        attach_q.put(_STOP)                 # трек 1 закончил выдачу вложений

        import time as _time
        t_join = _time.perf_counter()
        print(f"      [produce] → attach_thread.join() ...", flush=True)
        attach_thread.join()
        dt_join = _time.perf_counter() - t_join
        print(f"      [produce] ← attach_thread.join() готов за {dt_join:.1f}с", flush=True)
        
        t_join = _time.perf_counter()
        print(f"      [produce] → agent_threads.join() ({len(agent_threads)} нитей) ...", flush=True)
        for i, t in enumerate(agent_threads):
            t_join_one = _time.perf_counter()
            t.join()
            dt_join_one = _time.perf_counter() - t_join_one
            print(f"      [produce] ← agent_thread[{i}] ({t.name}) join за {dt_join_one:.1f}с", flush=True)
        dt_join = _time.perf_counter() - t_join
        print(f"      [produce] ← все agent_threads.join() готовы за {dt_join:.1f}с", flush=True)
        
        if moex_thread:
            ticker_q.put(_STOP)             # после барьера агентов тикеров больше не будет
            t_join = _time.perf_counter()
            print(f"      [produce] → moex_thread.join() ...", flush=True)
            moex_thread.join()
            dt_join = _time.perf_counter() - t_join
            print(f"      [produce] ← moex_thread.join() готов за {dt_join:.1f}с", flush=True)

    metrics.inc("messages_done", state.done)
    runlog.event("produce_done", done=state.done, fail=state.fail, todo=len(todo))
    print(f"\n{'='*60}", flush=True)
    print(f"=== ФАЗА ПРОИЗВОДСТВА: завершена ===", flush=True)
    print(f"=== сообщений={state.done} ошибок={state.fail} ===", flush=True)
    print(f"{'='*60}\n", flush=True)
    print(f"ПРОИЗВОДСТВО готово: сообщений={state.done} ошибок={state.fail}", flush=True)


# ---------------------------------------------------------------- STAGE 2: таргеты
def run_targets_stage(sell_out=None):
    print("\n=== STAGE 2: обработка тикеров из working.json ===", flush=True)
    if sell_out is None:
        sell_out = []
    with metrics.span("stage2"):
        data = working.load()
        # lock_timeout тоже повторяем: запись в TARGETS не состоялась, притворяться,
        # что сигнал обработан, незачем — иначе уровень теряется молча
        pending = [s for s in data["signals"]
                   if s.get("status") in ("pending", "lock_timeout")]
        if not pending:
            print("Нет незакрытых сигналов.", flush=True)
            return sell_out
        prev_ticker = None
        for idx, s in enumerate(pending, 1):
            try:
                prev_ticker = _process_signal(idx, len(pending), s, prev_ticker, sell_out)
            except Exception as e:
                metrics.inc("stage2_signal_errors")
                print(f"  [{idx}/{len(pending)}] ✗ {s.get('sid')}: {type(e).__name__}: {e}",
                      flush=True)
    return sell_out


def _process_signal(idx, total, s, prev_ticker, sell_out=None):
    """Один сигнал: резолв -> цена -> уровни в TARGETS. Возвращает предыдущий тикер
    (нужен, чтобы выдерживать паузу между запросами цен)."""
    sid = s.get("sid")
    runlog.set_ctx(msg_id=s.get("msg_id"), sid=sid, pass_kind="final_targets")
    ticker, reason = _resolve_ticker(s)
    if not ticker:
        metrics.inc("tickers_unresolved")
        print(f"  [{idx}/{total}] [?] тикер не определён ({reason}): "
              f"'{s.get('name')}' / код '{s.get('ticker')}'", flush=True)
        runlog.event("target_skipped", stage="final", outcome="unresolved",
                     reason=reason, name=s.get("name"), raw_ticker=s.get("ticker"))
        working.mark_signal_processed(sid, "unresolved",
                                     msg_id=s.get("msg_id"), ticker=s.get("ticker"))
        return prev_ticker
    if not s.get("verified"):
        # вчерашние непроверенные записи (судья не смог / падение на LM) в живые
        # файлы индикаторов не идут: пусть человек решит, досматривать или выбросить
        metrics.inc("unverified_not_applied")
        print(f"  [{idx}/{total}] [!] {s.get('name')}: verified=false — в TARGETS не пишу, "
              f"статус unverified", flush=True)
        runlog.event("target_skipped", stage="final", outcome="unverified", ticker=ticker,
                     name=s.get("name"), signal=s)
        working.mark_signal_processed(sid, "unverified",
                                     msg_id=s.get("msg_id"), ticker=s.get("ticker"))
        return prev_ticker

    name = INSTRUMENT_MAP.get(ticker, s.get("name", ticker))
    if prev_ticker is not None and ticker != prev_ticker:
        time.sleep(config.PRICE_PAUSE)   # последовательно + пауза, бан MOEX недопустим
    price = prices.fetch_price(ticker)
    print(f"  [{idx}/{total}] {name} ({ticker}) цена={price}₽", flush=True)
    if price is None:
        print(f"      цена недоступна — останется pending, повторим при следующем запуске",
              flush=True)
        runlog.event("target_skipped", stage="final", outcome="price_unavailable",
                     ticker=ticker, name=name)
        return ticker

    direction = _direction(s, sid)
    sign = -1 if direction == "short" else 1
    target = _num(s.get("target"), "target", sid)
    pct = _num(s.get("target_pct"), "target_pct", sid)
    stop = _num(s.get("stop"), "stop", sid)
    div = _num(s.get("dividend"), "dividend", sid) or 0
    ds, de, flag = _dates(s.get("date", ""), s.get("horizon"))
    tgt_color = targets.GREEN if direction == "long" else targets.RED
    stop_color = targets.RED if direction == "long" else targets.GREEN

    entries, how = [], []
    if target is not None:
        entries.append((target, tgt_color, ds, de, sid))
        how.append(f"таргет {target} из источника")
    elif pct is not None:
        calc = round(price * (1 + sign * pct / 100) - (div if direction == "long" else 0), 2)
        entries.append((calc, tgt_color, ds, de, f"{sid} расчёт_из_{pct}%"))
        how.append(f"таргет {calc} рассчитан из {pct}% и цены {price}")
    if stop is not None:
        entries.append((stop, stop_color, ds, de, sid))
        how.append(f"стоп {stop} из источника")
    elif target is not None or pct is not None:
        # стоп по правилу владельца — то же, что делает check_signal.py: если автор сигнала
        # числа не назвал, защитный уровень считаем от цены (лонг 90%, шорт 110%) и помечаем
        # в файле, что это правило, а не цитата
        coef = targets.STOP_RULE.get(direction, targets.STOP_RULE["long"])
        stop = round(price * coef, 2)
        metrics.inc("stops_by_owner_rule")
        entries.append((stop, stop_color, ds, de,
                        f"{sid} стоп_правило_{int(round(coef * 100))}%"))
        how.append(f"стоп {stop} по правилу {int(round(coef * 100))}% от цены {price} "
                   f"(в источнике стопа нет)")

    if not entries:
        metrics.inc("signals_without_levels")
        print(f"      в источнике нет ни одного числа (только взгляд/объёмы/новость) — "
              f"в TARGETS ничего не пишу", flush=True)
        runlog.event("target_skipped", stage="final", outcome="no_levels", ticker=ticker,
                     name=name, signal=s,
                     reason="в источнике нет ни target, ни %, ни стопа")
        working.mark_signal_processed(sid, "done",
                                     msg_id=s.get("msg_id"), ticker=s.get("ticker"))
        return ticker

    try:
        added = targets.add_levels(ticker, entries)
        # одна и та же реакция на цену для ручного и авто-пути (логика из check_signal.py)
        rules = targets.apply_price_rules(ticker, price, direction)
    except fslock.LockTimeout as e:
        # TARGETS занят другим процессом дольше LOCK_TIMEOUT: файла не коснулись,
        # поэтому статус lock_timeout (повторится в следующем прогоне), а не done
        metrics.inc("target_lock_timeouts")
        print(f"      ✗ запись в {ticker} НЕ ВЫПОЛНЕНА: {e}", flush=True)
        runlog.event("target_write_failed", stage="final", outcome="lock_timeout",
                     ticker=ticker, error=str(e))
        working.mark_signal_processed(sid, "lock_timeout",
                                     msg_id=s.get("msg_id"), ticker=s.get("ticker"))
        return ticker
    if rules["swept"]:
        print(f"      снесено просроченных линий: {len(rules['swept'])} {rules['swept']} "
              f"(журнал — TARGETS/history.log)", flush=True)
    if rules["closed"]:
        print(f"      цель достигнута: снят зелёный {rules['closed']}, "
              f"защитный красный {rules['stops'] or 'уже был'}", flush=True)
    if rules["breached"]:
        metrics.inc("stop_levels_breached", len(rules["breached"]))
        print(f"      🚨 цена {price} ниже красного {rules['breached']} — по вашему правилу "
              f"это «СРОЧНО ПРОДАТЬ», линию не трогаем", flush=True)
        if sell_out is not None:
            sell_out.append({"ticker": ticker, "name": name, "price": price,
                             "breached": list(rules["breached"]), "sid": sid})
    _plate(name, ticker, target, stop, price, s.get("date"), in_portfolio(ticker), added,
           flag, "; ".join(how))
    runlog.event("target_written", stage="final", outcome="done", ticker=ticker, name=name,
                 price=price, direction=direction, levels=entries, added=len(added),
                 how="; ".join(how), swept=rules["swept"], closed=rules["closed"],
                 breached=rules["breached"], in_portfolio=bool(in_portfolio(ticker)),
                 expired_flag=bool(flag))
    working.mark_signal_processed(sid, "done",
                                 msg_id=s.get("msg_id"), ticker=s.get("ticker"))
    return ticker


# ---------------------------------------------------------------- STAGE 2b: облигации
def run_bonds_stage():
    print("\n=== STAGE 2b: облигации из working.json ===", flush=True)
    with metrics.span("stage2b_bonds"):
        data = working.load()
        bonds = data.get("bonds", [])
        if not bonds:
            print("Облигаций нет.", flush=True)
            return
        metrics.inc("bonds_listed", len(bonds))
        print(f"Найдено упоминаний облигаций: {len(bonds)}")
        for b in bonds:
            isin = b.get("isin") or "(ISIN не в сообщении — нужен websearch)"
            if not b.get("isin"):
                metrics.inc("bonds_missing_isin")
            print(f"  - {b.get('name','?')}  ISIN: {isin}  [{b.get('date','')}]  {b.get('coupon_note','')}")
        try:
            subprocess.run([sys.executable, "-m", "lib.bond_coupons", "--week"],
                           cwd=config.ROOT, timeout=600)
        except Exception as e:
            metrics.inc("bond_coupons_failures")
            print(f"bond_coupons.py не отработал: {e}", flush=True)


# ---------------------------------------------------------------- ФИНАЛ (после барьера)
def run_final_phase():
    """Последовательно, после завершения производства, пять выводов:
    1) таргеты QUIK (из прогретого кэша цен), 2) HTML купонов, 3) интересные бонды,
    4) список акций к продаже (пробитые красные стопы из шага 1),
    5) ISIN интересных облигаций в interesting_bonds.md (резолв через MOEX, дописать новые)."""
    print(f"\n{'='*60}", flush=True)
    print(f"=== ФАЗА ФИНАЛА: старт ===", flush=True)
    print(f"{'='*60}", flush=True)
    print("\n=== ФИНАЛ: таргеты / купоны / бонды / продажа / ISIN ===\n", flush=True)
    with metrics.span("final"):
        print(f"\n--- Шаг 1/5: таргеты QUIK ---", flush=True)
        sell = run_targets_stage()          # 1) + сбор пробитых стопов
        print(f"\n--- Шаг 2/5: HTML купонов ---", flush=True)
        _render_coupon_html()               # 2) HTML купонов
        print(f"\n--- Шаг 3/5: интересные бонды ---", flush=True)
        _interesting_bonds_report()         # 3) интересные бонды
        print(f"\n--- Шаг 4/5: список к продаже ---", flush=True)
        _sell_report(sell)                   # 4) список к продаже
        print(f"\n--- Шаг 5/5: ISIN → interesting_bonds.md ---", flush=True)
        _interesting_bonds_isin()            # 5) ISIN → interesting_bonds.md (новые)
    print(f"\n{'='*60}", flush=True)
    print(f"=== ФАЗА ФИНАЛА: завершена ===", flush=True)
    print(f"{'='*60}\n", flush=True)


def _interesting_bonds_isin():
    """Шаг 5 финала: собрать ISIN по working.json:bonds через MOEX и дописать НОВЫЕ
    в interesting_bonds.md (в столбик). live-резолв по бумагам; сбой MOEX не роняет прогон."""
    try:
        from . import interesting_bonds
        _merged, new = interesting_bonds.run(live=True, verbose=False)
        runlog.event("interesting_bonds_isin", total=len(_merged), new=len(new),
                     new_isins=new)
        print(f"  [бонды→ISIN] в списке {len(_merged)}, новых добавлено {len(new)}"
              + (f": {', '.join(new)}" if new else ""), flush=True)
    except Exception as e:
        metrics.inc("interesting_bonds_failures")
        print(f"  [бонды→ISIN] не собрано: {type(e).__name__}: {e}", flush=True)


def _render_coupon_html(months=12):
    """HTML-график купонов функциями lib.coupon_chart (без подпрогона и без браузера)."""
    try:
        from lib import coupon_chart
    except Exception as e:
        metrics.inc("coupon_html_failures")
        print(f"  [HTML] coupon_chart недоступен: {e}", flush=True)
        return
    try:
        events, _skipped = coupon_chart.collect_payments(months)
        out = coupon_chart.write_html(events, months)
        print(f"  [HTML] купонный график: {out} ({len(events)} событий)", flush=True)
    except Exception as e:
        metrics.inc("coupon_html_failures")
        print(f"  [HTML] не собран: {type(e).__name__}: {e}", flush=True)


def _interesting_bonds_report():
    """Интересные бонды: working.json bonds, обогащённые данными MOEX через bond_coupons."""
    data = working.load()
    bonds = data.get("bonds", [])
    print(f"\n=== Интересные бонды (упомянуты в сигналах: {len(bonds)}) ===", flush=True)
    if not bonds:
        print("Упоминаний облигаций нет.", flush=True)
        return
    bond_map, cache = {}, {}
    try:
        from lib import bond_coupons as bc
        bond_map = bc.load_bond_map()
        cache = bc.load_coupon_cache()
    except Exception as e:
        print(f"  справочник MOEX недоступен ({e}) — показываю как есть", flush=True)
    today = date.today()
    for b in bonds:
        name = b.get("name", "?")
        isin = b.get("isin") or ""
        secid = None
        nearest = ""
        if bond_map:
            secid = bc.find_secid(name, bond_map) if name else None
            if not secid and isin:
                for sid, info in bond_map.items():
                    if info.get("isin") == isin:
                        secid = sid
                        break
        if secid:
            info = bc.fetch_bond_coupon(secid, cache)
            if info:
                dates, _mat, _fv = bc.compute_coupon_dates(info, today)
                upcoming = [d for d, v in dates if d >= today]
                if upcoming:
                    nearest = str(min(upcoming))
                if not isin:
                    isin = info.get("ISIN", "") or ""
        metrics.inc("bonds_reported")
        print(f"  - {name}  ISIN: {isin or '(нет ISIN)'}  SECID: {secid or '—'}"
              f"  Ближайшая выплата: {nearest or '—'}  [{b.get('date','')}]")
        runlog.event("bond_reported", msg_id=b.get("msg_id"), name=name, isin=isin,
                     secid=secid, nearest=nearest, coupon_note=b.get("coupon_note"),
                     date=b.get("date"))
    bc.save_coupon_cache(cache) if bond_map else None


def _sell_report(sell):
    """Список акций к продаже — из пробитых красных уровней TARGETS (breached)."""
    uniq = {}
    for r in sell:
        uniq.setdefault(r["ticker"], r)
    print(f"\n=== Акции к продаже (пробиты красные стопы: {len(uniq)}) ===", flush=True)
    if not uniq:
        print("Пробитых стопов нет — продавать по правилу нечего.", flush=True)
        return
    for r in uniq.values():
        print(f"  🚨 {r['name']} ({r['ticker']}): цена {r['price']} ниже стопа {r['breached']}")
        runlog.event("sell_signal", ticker=r["ticker"], name=r["name"], price=r["price"],
                     breached=r["breached"], sid=r.get("sid"))
    print(f"Итого к продаже: {len(uniq)} инструментов (источник — пробитые TARGETS).", flush=True)
