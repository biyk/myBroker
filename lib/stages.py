"""Стадии пайплайна: STAGE 1 (агент+судья по сообщениям), STAGE 2b (облигации), STAGE 2 (таргеты).
Порядок вызова: сначала bonds, потом акции (правило bond-check/AGENTS.md).
STAGE 1 работает в MAX_AGENTS потоков: текст уходит на OmniRouter (параллельно
можно), зрение — на LM Studio строго по очереди (лок внутри llm.llm_chat); PDF с
текстовым слоем до LM вообще не доходят."""
import json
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
               tickers, watchdog, working)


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


# 🔴 ПРОГРАММНЫЙ ГЕЙТ ПОСЛЕ СУДЬИ (замер 14.10, logs/run_20261014_155653, msg 2922 —
# дайджест Финам «Инсайты за последние 24 часа», где ни одной торговой идеи не было):
# модель тащила в сигналы описательные строки, а судья их пропускал. Два конкретных
# дефекта из того журнала: 1) name=«Полюс», а в ticker модель написала GMKN — резолвер
# доверяет ЯВНОМУ коду (resolve_verbose: «raw in INSTRUMENT_MAP» возвращается раньше,
# чем имя успели спросить), и уровень уехал бы в чужой файл; 2) «Цена #Полюс опережает
# индекс сектора «Материалы» на 3.6%» дала target_pct=3.6, из которого STAGE 2
# насинтезировал таргет 1162.39 («расчёт_из_3.6%») и стоп 1009.8. Промпты агента и
# судьи это уже запрещают, но промпт — рекомендация, а этот раздел — детерминированная
# страховка: проверки не требуют доверия ни к одной модели. Регресс:
# python tests/test_post_judge_gate.py
_RESOLVE_TRUSTED = ("alias", "exact", "token")   # по fuzzy-догадке код не перетираем

_PCT_DESCRIPTIVE = re.compile(
    r"опережа|отста|индекс|сектор|волатил|дивдох|доходност|за\s+(?:день|недел|месяц|год)"
    r"|привлекател|настроени|подорож|подешев|вырос|упал|падал", re.I)
_PCT_FORWARD = re.compile(
    r"потенциал|может\s+выраст|апсайд|upside|рост\s+на|ростом\s+на|цель[^%]{0,20}рост"
    r"|\+\s*\d", re.I)


def _recheck_ticker(sig):
    """Имя сильнее кода: название модель цитирует из сообщения, а код нередко
    галлюцинирует (Полюс → GMKN). Если имя уверенно резолвится в ДРУГОЙ тикер —
    перетираем. Возвращает строку-объяснение, если поправили, иначе None."""
    name = (sig.get("name") or "").strip()
    given = str(sig.get("ticker") or "").strip().upper()
    if not name or not given:
        return None
    resolved, reason = tickers.resolve_verbose(name, "")
    if not resolved or reason not in _RESOLVE_TRUSTED or resolved == given:
        return None
    sig["ticker"] = resolved
    return f"код '{given}' не соответствует имени «{name}» → '{resolved}' (резолвер: {reason})"


def _has_level(value):
    """target/stop названы источником в какой-либо форме (число или числовая строка)."""
    if value is None or isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        return True
    s = str(value).strip().replace("\u00a0", "").replace(" ", "").replace(",", ".").rstrip("%")
    try:
        return float(s) > 0
    except ValueError:
        return False


def _drop_descriptive_pct(sig, source_text):
    """Сигнал без явного таргета и стопа, но с «голым» процентом: смотрим, что это
    за число в источнике. Ищем вхождение «<число>%» (и кавычку цитаты из сигнала),
    читаем окно вокруг: проценты из описательных фраз («опережает индекс», «за день
    выросла», «доходность годовых») не апсайд — обнуляем. Число в источнике не
    нашлось или окно неоднозначное — не трогаем (это зона ответственности судьи)."""
    if _has_level(sig.get("target")) or _has_level(sig.get("stop")):
        return None
    pct = sig.get("target_pct")
    if isinstance(pct, str):
        # тихий перевод без _num: «нет»/пусто — не ошибка модели, а штатное «процента нет»
        s = pct.strip().replace("\u00a0", "").replace(" ", "").replace(",", ".").rstrip("%")
        try:
            pct = float(s)
        except ValueError:
            return None
    if not isinstance(pct, (int, float)) or isinstance(pct, bool) or not pct:
        return None
    windows = []
    text = (source_text or "") + "\n" + (sig.get("quote") or "")
    for fmt in ("%g", "%.1f", "%.2f"):
        s = fmt % abs(pct)
        for variant in (s, s.replace(".", ",")):
            start = 0
            while True:
                i = text.find(variant + "%", start)
                if i < 0:
                    break
                windows.append(text[max(0, i - 90):i + len(variant) + 40])
                start = i + 1
    quote = (sig.get("quote") or "").strip()
    if quote:
        windows.append(quote)
    if not windows:
        return None
    if any(_PCT_FORWARD.search(w) for w in windows):
        return None
    hit = next((w for w in windows if _PCT_DESCRIPTIVE.search(w)), None)
    if hit is None:
        return None
    sig["target_pct"] = None
    return (f"target_pct={pct} — не апсайд: в источнике «{hit.strip()}» — процент обнулён, "
            f"сигнал {sig.get('sid')} остаётся без уровней (в TARGETS не пойдёт)")


def _post_judge_gate(msg_id, source_text, final):
    """Обе детерминированные проверки по всем сигналам финального извлечения, каждая
    правка — громко в консоль и в журнал. Вызывается ПОСЛЕ судьи, ДО коммита —
    единственная точка, сходятся в ней все ветки (laya_race, split, json_agent, attach)."""
    fixes = []
    for sig in (final or {}).get("signals") or []:
        if not isinstance(sig, dict):
            continue
        why = _recheck_ticker(sig)
        if why:
            metrics.inc("gate_ticker_fixed")
            print(f"      [{msg_id}][гейт] {why}", flush=True)
            fixes.append(why)
        why = _drop_descriptive_pct(sig, source_text)
        if why:
            metrics.inc("gate_pct_dropped")
            print(f"      [{msg_id}][гейт] {why}", flush=True)
            fixes.append(why)
    if fixes:
        runlog.event("post_judge_gate", fixes=fixes, final=final)
    return final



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


def text_backend_label():
    """Одна строка «где живёт текст» — её печатают pre-flight и заголовки стадий.
    В LM-only режиме без режима размышления она неполна: именно `reasoning_effort`, а не
    потолок токенов, решает, доживёт ли ответ до заполненных строк формата (замер 21.10
    с потерянными ценами 560/940 — см. config.LM_REASONING_EFFORT)."""
    if config.TEXT_BACKEND == "omni" and config.OMNI_KEY:
        return f"OmniRouter {config.OMNI_MODEL}"
    lm = f"LM Studio {config.MODEL_PRIMARY}"
    if config.LM_REASONING_EFFORT:
        lm += f", reasoning={config.LM_REASONING_EFFORT}"
    return lm


def run_agent_stage(messages):
    backend = text_backend_label()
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

# Рабочие слоты: MAX_AGENTS — это одновременно РАБОТАЮЩИХ (Omni/HTTP) агентов, а не
# ждущих очереди на LM Studio. Нить пула агентов, уходя в очередь за _lm_lock, отдаёт
# свой слот (_release_slot_for_lm) и забирает обратно (_acquire_slot_after_lm).
#
# 🔴 СЛОТ ИМЕЕТ ПРАВО ДЕРЖАТЬ ТОЛЬКО Нить ПУЛА АГЕНТОВ. Замер 09.10
# (logs/run_20261009_104755): attach-трек и ноги гонки (`agent.extract_one` поднимает
# свой ThreadPoolExecutor с нитями `race*`) проходили ту же очередь LM и на выходе звали
# _acquire_slot_after_lm(); старый _worker_slot_acquire() не проверял, положен ли нити
# слот, — посторонняя нить брала чужой слот и умирала вместе с ним, счёт семафора не
# восстанавливался. При MAX_AGENTS=2 хватало ДВЕ таких очереди, чтобы свободных слотов
# стало нуля, и все нити пула встали на `_worker_slot_acquire()`: три часа тишины,
# ноль ESTABLISHED-сокетов у процесса, LM Studio отвечает за 77 мс, в журнале ни строки.
# Регресс: python tests/test_slot_leak.py
_work_slots: threading.Semaphore | None = None
_work_holding = threading.local()    # слот прямо сейчас у этой нити
_work_eligible = threading.local()   # этой нити вообще положено держать слот
_lm_lent = threading.local()         # ЭТА нить отдавала слот из-за очереди на LM
_slots_total = 0
_slots_taken = 0
_slots_lock = threading.Lock()
_slot_holders: set = set()
# всё ниже — только для диагностики зависаний (watchdog + предупреждения в очереди)
_queues: dict = {}                   # имя трека -> queue.Queue
_inflight: dict = {}                 # имя нити -> что делает и с какого момента
_inflight_lock = threading.Lock()
_stage_secs = threading.local()      # разбивка времени текущей задачи
_progress: "_MessageProgress | None" = None
# 🔴 СООБЩЕНИЯ, СНЯТЫЕ ЛОКАЛЬНОЙ МОДЕЛЬЮ. Пока OmniRouter мёртв, текст (агент, судья,
# облигации) снимает зрительная qwen3.6 — на тексте она даёт правдоподобные галлюцинации
# (AGENTS.md, кейс HEAD с выдуманными облигациями). Их надо знать по ИМЕНАМ, чтобы после
# починки роутера перепрогнать адресно: `python pipeline.py --produce-only --ids …`.
_degraded_msgs: dict = {}            # msg_id -> причина (кто именно снят локально)
_degraded_lock = threading.Lock()
DEGRADED_FILE = os.path.join(config.TEMP_DIR, "degraded_msg_ids.json")


def _reset_work_slots(n):
    """Инициализировать семафор на n активных слотов и зарегистрировать хуки llm."""
    global _work_slots, _slots_total, _slots_taken, _slot_holders
    _slots_total = max(1, n)
    _slots_taken = 0
    _slot_holders = set()
    _work_slots = threading.Semaphore(_slots_total)
    llm.set_lm_wait_hooks(_release_slot_for_lm, _acquire_slot_after_lm)


def _mark_slot_eligible():
    """Вход нити пула агентов: с этого момента нить имеет право держать рабочий слот.
    Все остальные нити (attach, `race*` из гонки, main, ручные вызовы) очереди на LM не
    отдают и не берут — иначе они уносят слот с собой (см. комментарий выше)."""
    _work_eligible.val = True


def slots_free():
    if _work_slots is None:
        return 0
    with _slots_lock:
        return max(0, _slots_total - _slots_taken)


def _slot_starve_budget():
    """Сколько разрешено стоять в очереди за рабочим слотом.

    Обычный бюджет — SLOT_STARVE_SEC. Когда текст не идёт на роутер (автомат открыт: там
    и мёртвый, и МЕДЛЕННЫЙ случай — `omni_dead()` отвечает на оба), ВЕСЬ текст сериализуется
    через один `_lm_lock`, и ждать слот четверть часа бессмысленно: держат его как раз те,
    кто стоит в очереди на зрение. Превысить MAX_AGENTS безопасно, LM всё равно сериализуется."""
    return config.SLOT_STARVE_SEC_DEGRADED if llm.omni_dead() else config.SLOT_STARVE_SEC


def _worker_slot_acquire(why=""):
    """Взять рабочий слот. Ждём НЕ молча: каждые SLOT_WARN_SEC — предупреждение с
    полным срезом состояния, чтобы «стою в очереди» было видно в логе.
    После SLOT_STARVE_SEC перестаём ждать и идём БЕЗ слота: хуже равновесия
    MAX_AGENTS, но висящий вечно прогон — хуже. Ошибка не теряется, она шумит.
    🔴 ПРИ МЁРТВОМ РОУТЕРЕ БЮДЖЕТ КОРОЧЕ (SLOT_STARVE_SEC_DEGRADED): весь текст тогда
    идёт через один `_lm_lock` (замер 13.10: нити ждали слот по 660-840с, а держали его
    те, кто стоит в очереди на зрение). Превысить MAX_AGENTS здесь безопасно — LM все
    равно сериализуется локом, — а вот висеть четверть часа ради формального равенства
    нельзя.
    🔴 ДАМП СТЕКОВ — ПО УДВОЕНИЮ ОЖИДАНИЯ, НЕ КАЖДЫЕ SLOT_WARN_SEC: тот же замер дал 90
    полных дампов за 28 минут, и в этом повторе утонуло всё полезное."""
    global _slots_taken
    if _work_slots is None or not getattr(_work_eligible, "val", False):
        return False
    if getattr(_work_holding, "val", False):
        return True
    name = threading.current_thread().name
    poll = max(1, config.SLOT_WAIT_POLL)
    warned = 0.0
    waited = 0.0
    dumped_at = 0.0          # когда последний раз просили у ватчдога полный срез
    starve = _slot_starve_budget()
    while True:
        if _work_slots.acquire(timeout=poll):
            with _slots_lock:
                _slots_taken += 1
                _slot_holders.add(name)
            _work_holding.val = True
            if waited:
                metrics.inc("slot_waits")
                print(f"      [слот] {name} дождался слот через {waited:.0f}с "
                      f"(свободно {slots_free()}/{_slots_total})", flush=True)
            return True
        waited += poll
        # 🔴 БЮДЖЕТ ПЕРЕСЧИТЫВАЕМ НА КАЖДОМ ШАГЕ (замер 13.10, logs/run_20261013_143641):
        # нить начала ждать слот, когда роутер был ещё жив, автомат открылся посреди ожидания,
        # а snapshot-бюджет остался 900с — attach-задача msg=2906 висела 546с при 120с,
        # положенных в деградации. Укорочение бюджета задним числом ничего не ломает: оно лишь
        # говорит «не жди больше» тому, кто уже waited дольше нового порога.
        starve = _slot_starve_budget()
        if starve and waited >= starve:
            metrics.inc("slot_starve_giveups")
            print(f"      [слот] ✗ {name} ждал слот {waited:.0f}с и НЕ дождался "
                  f"(свободно {slots_free()}/{_slots_total}, заняли {sorted(_slot_holders)}, "
                  f"бюджет {starve}с, {why or 'без причины'}) — иду работать без слота, иначе "
                  f"прогон встанет навсегда", flush=True)
            runlog.event("slot_starve_giveup", thread=name, waited_sec=round(waited, 1),
                         why=why, slots=slots_free(), slots_total=_slots_total,
                         starve_sec=starve, omni_dead=llm.omni_dead(),
                         holders=sorted(_slot_holders))
            watchdog.dump(reason=f"{name} не дождался слот за {waited:.0f}с — идём без него",
                          diag=work_diagnostics())
            return False
        if waited - warned >= config.SLOT_WARN_SEC:
            warned = waited
            metrics.inc("slot_starved")
            print(f"      [слот] ⚠ {name} ждёт рабочий слот {waited:.0f}с — "
                  f"свободно {slots_free()}/{_slots_total}, заняли {sorted(_slot_holders)}, "
                  f"{why or 'без причины'}", flush=True)
            if dumped_at <= 0.0 or waited >= 2 * dumped_at:
                dumped_at = waited
                watchdog.dump(reason=f"{name} ждёт слот {waited:.0f}с ({why or 'без причины'})",
                              diag=work_diagnostics())


def _worker_slot_release():
    global _slots_taken
    if _work_slots is None or not getattr(_work_holding, "val", False):
        return
    name = threading.current_thread().name
    _work_slots.release()
    _work_holding.val = False
    with _slots_lock:
        _slots_taken = max(0, _slots_taken - 1)
        _slot_holders.discard(name)


def _release_slot_for_lm():
    """Хук перед блокирующим _lm_lock.acquire(): отдать СВОЙ слот активного агента.
    Для нитей, слот не держивающих (_attach_worker, нити гонки, ручные вызовы) — no-op:
    именно эта проверка и лечит утечку слотов."""
    if not getattr(_work_holding, "val", False):
        return False
    _worker_slot_release()
    _lm_lent.val = True
    return True


def _acquire_slot_after_lm():
    """Хук после _lm_lock: встать в очередь за слотом обратно, НО только если лично
    мы его отдавали. Раньше сюда приходила чужая нить и брала слот, которого у неё
    никогда не было, — семафор обнулялся за два сообщения и прогон вставал."""
    if not getattr(_lm_lent, "val", False):
        return False
    _lm_lent.val = False
    return _worker_slot_acquire(why="возврат слота после очереди на LM")


def _set_inflight(msg_id, kind, stage):
    """Заметка «что делает эта нить и с какого момента» — её печатает ватчдог."""
    name = threading.current_thread().name
    with _inflight_lock:
        rec = _inflight.get(name) or {"t0": time.perf_counter()}
        rec.update(msg_id=msg_id, kind=kind, stage=stage, t_stage=time.perf_counter())
        _inflight[name] = rec


def _add_stage_sec(key, sec):
    """Копилка разбивки по текущей задаче (очередь/агент/судья/коммит)."""
    secs = getattr(_stage_secs, "kv", None)
    if secs is None:
        secs = _stage_secs.kv = {}
    secs[key] = round(secs.get(key, 0.0) + sec, 1)
    return secs


def _pop_stage_secs():
    secs = dict(getattr(_stage_secs, "kv", {}) or {})
    _stage_secs.kv = {}
    return secs


def _qsize(q):
    try:
        return q.qsize()
    except Exception:
        return "?"


def work_diagnostics():
    """Срез состояния производства: слоты, держатели, очереди, лок LM, что в работе.
    Ватчдог и предупреждения печатают именно его."""
    now = time.perf_counter()
    with _inflight_lock:
        inflight = [f"{name}:msg={rec.get('msg_id')}/{rec.get('kind')}/{rec.get('stage')} "
                    f"уже {now - rec.get('t_stage', now):.0f}с"
                    for name, rec in _inflight.items()]
    try:
        lm = llm.lm_lock_state()
    except Exception as e:
        lm = {"ошибка": f"{type(e).__name__}: {e}"}
    # «Лок LM свободен, а сообщение висит 750с» (замер 09.10) означает, что нить стоит не в
    # очереди на зрение, а в молчаливом ожидании OmniRouter. Без этой строки в дампе
    # это неотличимо одно от другого.
    try:
        omni = llm.omni_breaker_state()
    except Exception as e:
        omni = {"ошибка": f"{type(e).__name__}: {e}"}
    prog = _progress.summary() if _progress else {}
    return {"slots": f"{slots_free()}/{_slots_total}",
            "holders": sorted(_slot_holders),
            "queues": {k: _qsize(v) for k, v in _queues.items()},
            "lm_lock": lm,
            "omni": omni,
            "inflight": inflight,
            "progress": prog}


def _mark_degraded_message(msg_id, why):
    """Записать сообщение, вердикт по которому снят локальной моделью."""
    with _degraded_lock:
        _degraded_msgs.setdefault(msg_id, why)


def degraded_msg_ids():
    with _degraded_lock:
        return dict(_degraded_msgs)


def report_degraded_messages():
    """Итог производства: что перепрогонять. Пишет temp/degraded_msg_ids.json
    (его же может съесть ручной перепрогон --ids).

    🔴 ФОРМУЛИРОВКА ЗАВИСИТ ОТ РЕЖИМА (замер 21.10): при TEXT_BACKEND=lm локальная
    модель и есть штатный бэкенд — OmniRouter не вызывается вовсе, «чинить» нечего.
    Там в список попадают только сообщения с припаркованными кусками (бюджет дробления
    исчерпан), и совет «перепрогнать после починки OmniRouter» — ложь; метрика
    messages_from_local_model врёт про деградацию. Файл и список на перепрогон — те же."""
    bad = degraded_msg_ids()
    if not bad:
        return
    omni_mode = config.TEXT_BACKEND == "omni" and bool(config.OMNI_KEY)
    if omni_mode:
        metrics.inc("messages_from_local_model", len(bad))
    ids = ",".join(str(k) for k in sorted(bad, key=lambda x: str(x)))
    try:
        os.makedirs(config.TEMP_DIR, exist_ok=True)
        with open(DEGRADED_FILE, "w", encoding="utf-8") as f:
            json.dump({"msg_ids": sorted(bad, key=lambda x: str(x)),
                       "why": {str(k): v for k, v in bad.items()},
                       "hint": f"python pipeline.py --produce-only --ids {ids}"},
                      f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"      [деградация] не записал {DEGRADED_FILE}: {type(e).__name__}: {e}",
              flush=True)
    if omni_mode:
        print(f"      ⚠ ЛОКАЛЬНОЙ моделью снято сообщений: {len(bad)} — перепрогнать после "
              f"починки OmniRouter:\n          python pipeline.py --produce-only --ids {ids}",
              flush=True)
    else:
        print(f"      ⚠ Не до конца обработанных сообщений (припаркованы куски): {len(bad)} "
              f"— допрогнать (текст и так на LM Studio, роутер не при чём):\n"
              f"          python pipeline.py --produce-only --ids {ids}", flush=True)
    runlog.event("degraded_messages", n=len(bad), msg_ids=sorted(bad, key=lambda x: str(x)),
                 why={str(k): v for k, v in bad.items()})


class _MessageProgress:
    """Время КАЖДОГО сообщения: сколько задача висела в очереди, сколько реально
    считала, когда сообщение закрыто целиком и сколько шёл весь прогон. Владелец
    просил прямо: «пусть пишет время каждого сообщения, чтобы было понятно, как долго
    всё висит». В консоль — строка на каждую готовую задачу, в JSONL — события
    `agent_task` и `message_ready`."""

    def __init__(self, total_msgs):
        self.total = max(0, int(total_msgs))
        self.done_msgs = 0
        self.t_run0 = time.perf_counter()
        self._lock = threading.Lock()
        self._per = {}

    def plan(self, msg_id, n_tasks):
        with self._lock:
            self._per[msg_id] = {"t0": time.perf_counter(), "t_finish": None,
                                 "tasks": max(1, int(n_tasks)), "done": 0,
                                 "sec": []}

    @staticmethod
    def _dur(rec, now=None):
        """Сколько шло сообщение: от плана до закрытия, а незакрытое — до сейчас.
        Без t_finish все «долгие» в итоговом отчёте выглядели бы одинаково: их
        возраст = время с начала прогона, а не длительность обработки."""
        if rec["t_finish"] is not None:
            return rec["t_finish"] - rec["t0"]
        return (now or time.perf_counter()) - rec["t0"]

    def task_done(self, msg_id, kind, sec, queue_wait):
        with self._lock:
            rec = self._per.get(msg_id)
            if rec is None:
                return None
            rec["done"] += 1
            rec["sec"].append(round(sec, 1))
            now = time.perf_counter()
            finished = rec["done"] >= rec["tasks"] and rec["t_finish"] is None
            if finished:
                rec["t_finish"] = now
                self.done_msgs += 1
            return {"msg_tasks": rec["done"], "msg_total_tasks": rec["tasks"],
                    "msg_elapsed": now - rec["t0"],
                    "msg_secs": list(rec["sec"]),
                    "task_sec": sec, "queue_wait": queue_wait,
                    "msg_finished": finished, "msgs_done": self.done_msgs,
                    "run_elapsed": now - self.t_run0}

    def line_suffix(self, snap):
        """Хвост общей строки: прогресс прогона и слоты — по ним видно, встал ли он."""
        return (f" | прогон {snap['msgs_done']}/{self.total} сообщ. "
                f"{snap['run_elapsed']:.0f}с | слоты {slots_free()}/{_slots_total}")

    def summary(self):
        now = time.perf_counter()
        with self._lock:
            return {"msgs_done": self.done_msgs, "msgs_total": self.total,
                    "run_sec": round(now - self.t_run0, 1),
                    "per_msg": {str(k): {"tasks": f"{v['done']}/{v['tasks']}",
                                         "sec": v["sec"],
                                         "age": round(time.perf_counter() - v["t0"], 1),
                                         "msg_sec": round(self._dur(v, now), 1),
                                         "state": "готово" if v["t_finish"] else
                                                  f"в работе {self._dur(v, now):.0f}с"}
                                for k, v in self._per.items()}}

    def report_slowest(self):
        """Итог производства: время КАЖДОГО сообщения, от самых долгих. Незакрытые
        (сорвались/не дождались задач) помечены — они и есть главные подозреваемые."""
        now = time.perf_counter()
        with self._lock:
            rows = sorted(((self._dur(v, now), k, v) for k, v in self._per.items()),
                          key=lambda kv: -kv[0])
        if not rows:
            return
        print("      время по сообщениям (долгие первыми):", flush=True)
        for dur, mid, v in rows:
            tail = ("готово" if v["t_finish"] else
                    "НЕ ЗАКРЫТО (задач пришло меньше, чем запланировано)")
            print(f"        msg {mid}: всего {dur:.1f}с, "
                  f"задач {v['done']}/{v['tasks']}, задачи по времени {v['sec']} — {tail}",
                  flush=True)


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
    _set_inflight(msg["id"], branch, "судья/коммит")
    print(f"      [judge_commit] {thread_name} msg_id={msg['id']} branch={branch} extraction={'есть' if extraction is not None else 'None'} attachment={'есть' if attachment_text else 'нет'}", flush=True)
    if extraction is None:
        _set_inflight(msg["id"], branch, "агент (JSON)")
        print(f"      [judge_commit] {thread_name} → extract_signals (старый JSON-агент) ...", flush=True)
        t_ext = _time.perf_counter()
        extraction = agent.extract_signals(msg["id"], seg_text, attachment_text)
        dt_ext = _time.perf_counter() - t_ext
        _add_stage_sec("агент", dt_ext)
        print(f"      [judge_commit] {thread_name} ← extract_signals готов за {dt_ext:.1f}с: signals={len(extraction.get('signals') or [])} bonds={len(extraction.get('bonds') or [])}", flush=True)
    empty = not extraction.get("signals") and not extraction.get("bonds")
    if empty:
        # судья дорог и на «тут ничего нет» не думает: проверять нечего
        metrics.inc("judge_skipped_empty")
        verified, final, problems = True, extraction, []
        runlog.event("judge_skipped", reason="извлечение пустое — проверять нечего")
    else:
        _set_inflight(msg["id"], branch, "судья")
        print(f"      [judge_commit] {thread_name} → judge_extraction ...", flush=True)
        t_judge = _time.perf_counter()
        verified, final, problems = agent.judge_extraction(
            seg_text, attachment_text, extraction)
        dt_judge = _time.perf_counter() - t_judge
        _add_stage_sec("судья", dt_judge)
        print(f"      [judge_commit] {thread_name} ← judge_extraction готов за {dt_judge:.1f}с verified={verified}", flush=True)
    # 🔴 детерминированная страховка после судьи (случай msg 2922 — см. _post_judge_gate)
    final = _post_judge_gate(msg["id"], (seg_text or "") + "\n" + (attachment_text or ""), final)
    n_sig = len(final.get("signals") or [])
    n_bond = len(final.get("bonds") or [])
    _set_inflight(msg["id"], branch, "коммит в working.json")
    t_commit = _time.perf_counter()
    working.commit(msg["id"], msg["date"], final, msg["source"], verified)
    _add_stage_sec("коммит", _time.perf_counter() - t_commit)
    dt_total = _time.perf_counter() - t0
    # 🔴 ЗАПИСЬ ДЕГРАДАЦИИ: если в этом проходе хотя бы один текстовый удар
    # достался LM Studio (роутер мёртв/отказал), вердикт снят зрительной моделью — она
    # на тексте галлюцинирует. Такое сообщение запоминаем по имени, чтобы после починки
    # роутера перепрогнать адресно, а не гадать по факту «прогон прошёл».
    degraded_pass = llm.any_local_fallback()
    if degraded_pass:
        _mark_degraded_message(msg["id"], branch)
    runlog.event("commit", branch=branch, verified=bool(verified), problems=problems,
                 degraded=bool(degraded_pass),
                 n_signals=n_sig, n_bonds=n_bond, empty=bool(empty),
                 seconds=round(dt_total, 1), stages=_pop_stage_secs(),
                 extraction=final, committed=True)
    for p in problems:
        print(f"      [{msg['id']}][судья] {p}", flush=True)
    if not verified:
        metrics.inc("messages_committed_unverified")
    print(f"      [judge_commit] {thread_name} msg_id={msg['id']} всего за {dt_total:.1f}с", flush=True)
    return final


def _park_atom(msg, seg, reason=None, outcome="split_parked", quiet=False):
    """Неразделимый атом (в одной фразе 2+ бумаг) → паркуем с составным id
    {msg_id}:{абзац}:{строка} вместо числового msg_id: адресно, чтобы будущий алгоритм
    дошёл ровно до него (текст атома храним рядом).
    Тот же механизм паркует и куски, НЕ дошедшие до конца из-за бюджета сообщения
    (`reason`/`outcome` другие, а идеология та же: ничего не выбрасываем)."""
    p, l = seg.get("seg") or (0, 0)
    comp = f"{msg['id']}:{p}:{l}"
    working.add_deferred(comp, reason or "не разделилось: несколько бумаг в одной фразе",
                         msg["date"], text=seg.get("text", ""))
    if not quiet:
        print(f"      [{comp}] ⏭ атом отложен: "
              f"{'несколько бумаг' if reason is None else 'бюджет сообщения'}", flush=True)
    runlog.event("commit", branch="laya_race", outcome=outcome, seg_id=comp,
                 seg_text=seg.get("text", ""), defer_reason=reason,
                 committed=False)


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
    # 🔴 НАСТЕННЫЙ ОТСЧЁТ НА ВСЁ СООБЩЕНИЕ (и дробление, и каждый кусок): бюджет
    # ветки дробления считается отсюда, а НЕ от цикла коммитов — `split_and_extract`
    # тоже гоняет модель на классификацию кусков, и без этого её работа в бюджет не
    # попала бы (замер 13.10: msg 2913 шёл 540с+, а учтено было только время кусков).
    t_msg = time.perf_counter()
    # новое сообщение — новый накопленный признак «текст снимала локальная модель»
    llm.reset_text_backends()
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
        for idx, seg in enumerate(segments):
            if seg["result"] == "deferred":
                _park_atom(msg, seg)
                parked += 1
                continue
            # 🔴 ПОТОЛОК НА ВЕСЬ ЦИКЛ КУСКОВ (замер 13.10, logs/run_20261013_170545):
            # каждый кусок — отдельная гонка+судья+коммит. С живым роутером это 3-6с,
            # при открытом автомате — очередь на `_lm_lock` по 100-250с на кусок, и
            # сообщение из 3+ кусков шло 540с+, занимая рабочий слот, который при
            # MAX_AGENTS=2 и есть половина производства. Недошедшие куски НЕ теряются:
            # паркуются составным id и попадают в список адресного перепрогона.
            if config.MESSAGE_BUDGET_SEC and config.MESSAGE_BUDGET_SEC > 0:
                left = (config.MESSAGE_BUDGET_SEC
                        - (time.perf_counter() - t_msg))
                if left < config.SEGMENT_MIN_USEFUL_SEC:
                    rest = segments[idx:]
                    n_open = sum(1 for s in rest if s["result"] != "deferred")
                    print(f"      [{msg['id']}] ⏳ бюджет дробления MESSAGE_BUDGET_SEC="
                          f"{config.MESSAGE_BUDGET_SEC}с исчерпан: осталось {left:.0f}с, "
                          f"незакрытых кусков {n_open} (кусок на локальной модели стоит "
                          f"десятки секунд, начинать его уже нечем). Паркую, "
                          + ("перепрогон после починки роутера" if config.TEXT_BACKEND == "omni"
                             else "допрогон со свежим бюджетом"), flush=True)
                    metrics.inc("message_budget_parks")
                    runlog.event("message_budget", budget_sec=config.MESSAGE_BUDGET_SEC,
                                 elapsed_sec=round(time.perf_counter() - t_msg, 1),
                                 left_sec=round(left, 1), n_parked=n_open,
                                 note="остаток кусков припаркован составными id, "
                                      "сообщение добавлено в список перепрогона")
                    # msg_id в список на адресный перепрогон — тем же механизмом, что и
                    # деградация: молча припарковать и забыть = потерять сигнал
                    _mark_degraded_message(msg["id"], "бюджет дробления исчерпан")
                    for s in rest:
                        if s["result"] == "deferred":
                            _park_atom(msg, s, quiet=True)
                        else:
                            _park_atom(
                                msg, s,
                                reason=(f"бюджет сообщения "
                                        f"MESSAGE_BUDGET_SEC={config.MESSAGE_BUDGET_SEC}с "
                                        f"исчерпан — кусок не обрабатывался, перепрогонить"),
                                outcome="split_budget_parked", quiet=True)
                    parked += len(rest)
                    break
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
    Omni падает и текст уходит на LM — нить освобождает СВОЙ слот активного
    агента и встаёт в очередь на LM; в это время слот занимает другая нить.
    Разрешение держать слот выдаётся только здесь (`_mark_slot_eligible`) —
    нити, поднятые изнутри задачи (ноги гонки `race*`), слот не берут."""
    import time as _time
    thread_name = threading.current_thread().name
    _mark_slot_eligible()
    while True:
        t_get = _time.perf_counter()
        task = agent_q.get()
        dt_get = _time.perf_counter() - t_get
        if task is _STOP:
            print(f"      [agent_worker] {thread_name} получил _STOP (ждал {dt_get:.1f}с) → выход", flush=True)
            break
        msg = task["msg"]
        print(f"      [agent_worker] {thread_name} получил задачу (kind={task['kind']}, msg_id={msg['id']}) после ожидания {dt_get:.1f}с", flush=True)
        runlog.set_ctx(msg_id=msg["id"], pass_kind=task["kind"])
        _set_inflight(msg["id"], task["kind"], "жду рабочий слот")
        t_slot = _time.perf_counter()
        _worker_slot_acquire(why=f"msg={msg['id']} kind={task['kind']}")
        dt_slot = _time.perf_counter() - t_slot
        if dt_slot >= 1:
            print(f"      [agent_worker] {thread_name} msg_id={msg['id']} ждал рабочий слот "
                  f"{dt_slot:.1f}с (свободно {slots_free()}/{_slots_total})", flush=True)
        try:
            t_work = _time.perf_counter()
            try:
                _set_inflight(msg["id"], task["kind"], "извлечение/судья/коммит")
                if task["kind"] == "text":
                    final = _extract_judge_commit(msg, msg["text"], "")
                else:
                    final = _extract_judge_commit(msg, msg["text"], task["recognized"])
                dt_work = _time.perf_counter() - t_work
                state.mark_done(msg["id"])
                snap = _progress.task_done(msg["id"], task["kind"], dt_work,
                                           dt_get) if _progress else None
                suffix = _progress.line_suffix(snap) if snap else ""
                # время КАЖДОЙ задачи и каждого сообщения — по нему видно, на чём
                # прогон жрёт время: модель, очередь на LM или ожидание слота
                detail = f"задача {dt_work:.1f}с"
                if dt_get >= 1:
                    detail += f" | в очереди {dt_get:.1f}с"
                if dt_slot >= 1:
                    detail += f" | ждал слот {dt_slot:.1f}с"
                print(f"      [{msg['id']}][{task['kind']}] ✓ {detail}{suffix}", flush=True)
                runlog.event("agent_task", outcome="done", task_kind=task["kind"],
                             seconds=round(dt_work, 1),
                             queue_wait_sec=round(dt_get, 1),
                             slot_wait_sec=round(dt_slot, 1),
                             msg_tasks=snap and snap["msg_tasks"],
                             msg_total_tasks=snap and snap["msg_total_tasks"],
                             msg_elapsed_sec=snap and round(snap["msg_elapsed"], 1),
                             msgs_done=snap and snap["msgs_done"],
                             run_sec=snap and round(snap["run_elapsed"], 1),
                             slots_free=slots_free(), slots_total=_slots_total)
                if snap and snap["msg_finished"]:
                    print(f"      [{msg['id']}] ✓ СООБЩЕНИЕ ЦЕЛИКОМ за {snap['msg_elapsed']:.1f}с "
                          f"(задач {snap['msg_total_tasks']}, времена задач {snap['msg_secs']})"
                          f"{suffix}", flush=True)
                    runlog.event("message_ready", outcome="done",
                                 seconds=round(snap["msg_elapsed"], 1),
                                 tasks=snap["msg_total_tasks"],
                                 task_secs=snap["msg_secs"],
                                 msgs_done=snap["msgs_done"], total=_progress.total)
                if moex_enabled and final:
                    for sig in final.get("signals", []):
                        t, _reason = _resolve_ticker(sig)
                        if t:
                            ticker_q.put(t)
            except Exception as e:
                state.mark_fail()
                metrics.inc("messages_failed")
                if _progress is not None:
                    _progress.task_done(msg["id"], task["kind"],
                                        _time.perf_counter() - t_work, dt_get)
                print(f"    ✗ msg_id={msg['id']} ({task['kind']}): {type(e).__name__}: {e}", flush=True)
                runlog.error(msg_id=msg["id"], exc=e, pass_kind=task["kind"],
                             stage="agent_worker",
                             seconds=round(_time.perf_counter() - t_work, 1))
        finally:
            _set_inflight(msg["id"], task["kind"], "жду следующую задачу")
            _worker_slot_release()


def _attach_worker(attach_q, agent_q, n_agents):
    """Трек 2: одна нить разбора вложений. Зрение сериализовано _lm_lock внутри llm,
    PDF с текстовым слоем LM не трогает. Готовые тексты кладёт в очередь агентов."""
    import time as _time
    thread_name = threading.current_thread().name
    while True:
        t_get = _time.perf_counter()
        # ватчдог должен отличать «разбираю вложение» от «сижу без работы в attach_q»:
        # без этой заметки простой выглядел бы как вечный разбор последнего файла
        _set_inflight(None, "attach", "ждёт задачу в attach_q")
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
        _set_inflight(msg["id"], "attach", f"разбор вложения {label}")
        t_wait_parse = _time.perf_counter()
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
                         seconds=round(dt_parse, 1),
                         queue_pos=_qsize(attach_q), text=recognized)
            agent_q.put({"kind": "attach", "msg": msg, "att": att, "recognized": recognized})
        except Exception as e:
            metrics.inc("attachment_failures")
            dt_parse = _time.perf_counter() - t_wait_parse
            print(f"    [вложение] ошибка разбора {label}: {e} (за {dt_parse:.1f}с)", flush=True)
            runlog.error(msg_id=msg["id"], exc=e, stage="attach", attachment=label,
                         seconds=round(dt_parse, 1), queue_pos=_qsize(attach_q))
            # задача в agent_q НЕ ушла, но засчитана быть обязана: иначе «сообщение
            # целиком» так и не напечатается, а вразрез с реальностью врать нельзя
            if _progress is not None:
                snap = _progress.task_done(msg["id"], "attach_fail", dt_parse, dt_get)
                if snap and snap["msg_finished"]:
                    print(f"      [{msg['id']}] ✓ СООБЩЕНИЕ ЦЕЛИКОМ за {snap['msg_elapsed']:.1f}с "
                          f"(задач {snap['msg_total_tasks']}, часть с ошибками)"
                          f"{_progress.line_suffix(snap)}", flush=True)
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


def _diag_line(d):
    """Одна строка из среза состояния — для join-сердцебиения и предупреждений."""
    lm = d.get("lm_lock") or {}
    omni = d.get("omni") or {}
    inflight = d.get("inflight") or []
    if config.TEXT_BACKEND != "omni" or not config.OMNI_KEY:
        # В lm-режиме роутер не вызывается вовсе — печатать «Omni жив» про несуществующую
        # зависимость (замер 21.10): оператор ищет проблему в роутере, которого нет.
        omni_txt = "OmniRouter выключен (текст: LM Studio)"
    elif omni.get("open"):
        omni_txt = (f"Omni мёртв: автомат открыт ещё на {omni.get('seconds_left')}с "
                    f"(отказов подряд {omni.get('fail_streak')}; {omni.get('reason')})")
    elif omni.get("fail_streak", 0):
        # 🔴 «OMNI ЖИВ» ПРИ НЕПОДНЯТОМ РОУТЕРЕ — ЭТО ВРЁДНАЯ СТРОКА (замер 13.10,
        # logs/run_20261013_162933): окно истекло, а успеха с тех пор НЕ БЫЛО, и сердцебиение
        # печатало «Omni жив (отказов подряд 7)» — ровно за десять секунд до того, как
        # провалившийся зонд открыл окно на 1200с. Состояние «автомат выпущен» ≠ «роутер
        # здоров»: первое значит лишь то, что следующий удар попробует проверить роутер.
        omni_txt = (f"Omni под проверкой: окно автомата истекло, отказов подряд "
                    f"{omni.get('fail_streak')} с тех пор (успеха ещё не было; "
                    f"причина: {omni.get('reason')})")
    else:
        omni_txt = "Omni жив (отказов подряд 0)"
    if omni_txt.startswith("Omni ") and not omni.get("open"):
        slow = omni.get("slow_streak", 0)
        if slow:
            # Замер 13.10: «Omni жив» при свободном локе LM и нуле коммитов означало, что
            # роутер НЕ мёртвый, а МЕДЛЕННЫЙ: любой успешный ответ обнулял счётчик
            # отказов, и строка врела ровно тогда, когда была нужна. Теперь медленные
            # подряд видны здесь же.
            omni_txt += (f", медленных подряд {slow} "
                         f"(порог {config.OMNI_SLOW_SEC}с)")
    return (f"слоты {d.get('slots')}, держат {d.get('holders')}, "
            f"очереди {d.get('queues')}, "
            f"лок LM: {lm.get('holder', '?')} держит {lm.get('held_sec', '?')}с "
            f"(в очереди {lm.get('waiters', '?')}), {omni_txt}, "
            f"в работе: {'; '.join(inflight) if inflight else '—'}")


def _join_heartbeat(thread, what, slice_sec=None):
    """Ждём нить, но НЕ молча: каждые slice_sec — строка с очередями/слотами/локом LM.
    Именно на барьерах join прогон чаще всего и висит (замер 09.10:
    `attach_thread.join()` = 2859.5с, и у оператора перед глазами было одно слово —
    «...»). Возвращает (секунды_ожидания, сколько_сердцебиений_напечатали)."""
    slice_sec = slice_sec or max(15, config.WATCHDOG_SEC)
    t0 = time.perf_counter()
    beats = 0
    while thread.is_alive():
        thread.join(timeout=slice_sec)
        if not thread.is_alive():
            break
        beats += 1
        dt = time.perf_counter() - t0
        d = work_diagnostics()
        print(f"      [join] жду {what} уже {dt:.0f}с: {_diag_line(d)}", flush=True)
        runlog.event("join_wait", waiting=what, seconds=round(dt, 1), **d)
    return time.perf_counter() - t0, beats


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
    global _progress
    print(f"\n{'='*60}", flush=True)
    print(f"=== ФАЗА ПРОИЗВОДСТВА: старт ===", flush=True)
    print(f"{'='*60}", flush=True)
    backend = text_backend_label()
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
    # регистрации очередей для срезов состояния: ватчдог обязан показать, что стоит
    # не «в пустоте», а с N задач в agent_q и незакрытым attach_q
    _queues.clear()
    _queues.update({"agent_q": agent_q, "attach_q": attach_q, "ticker_q": ticker_q})

    # сколько задач ждём по каждому сообщению: текст + каждое вложение. Без этого
    # строка «сообщение целиком» не сошлась бы с реальностью
    _progress = _MessageProgress(len(todo))
    for msg in todo:
        n_tasks = (1 if msg["text"].strip() else 0) + len(msg.get("attachments") or [])
        if n_tasks:
            _progress.plan(msg["id"], n_tasks)
    watchdog.start(diag=work_diagnostics)
    try:
        return _produce_locked(todo, agent_q, attach_q, ticker_q, state, moex_enabled,
                               no_fetch)
    finally:
        watchdog.stop()


def _produce_locked(todo, agent_q, attach_q, ticker_q, state, moex_enabled, no_fetch):
    """Тело производства: поднять нити, выдать задачи, дождаться барьеров. Отделено,
    чтобы `watchdog.stop()` гарантированно случился и на исключении, и на успехе."""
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
        dt_join, beats = _join_heartbeat(attach_thread, "attach_thread")
        print(f"      [produce] ← attach_thread.join() готов за {dt_join:.1f}с "
              f"(сердцебиений: {beats})", flush=True)
    
        t_join = _time.perf_counter()
        print(f"      [produce] → agent_threads.join() ({len(agent_threads)} нитей) ...", flush=True)
        for i, t in enumerate(agent_threads):
            print(f"      [produce] → agent_thread[{i}] ({t.name}) join ...", flush=True)
            dt_one, beats = _join_heartbeat(t, f"agent_thread[{i}] ({t.name})")
            print(f"      [produce] ← agent_thread[{i}] ({t.name}) join за {dt_one:.1f}с "
                  f"(сердцебиений: {beats})", flush=True)
        dt_join = _time.perf_counter() - t_join
        print(f"      [produce] ← все agent_threads.join() готовы за {dt_join:.1f}с", flush=True)
    
        if moex_thread:
            ticker_q.put(_STOP)             # после барьера агентов тикеров больше не будет
            t_join = _time.perf_counter()
            print(f"      [produce] → moex_thread.join() ...", flush=True)
            dt_join, beats = _join_heartbeat(moex_thread, "moex_thread")
            print(f"      [produce] ← moex_thread.join() готов за {dt_join:.1f}с "
                  f"(сердцебиений: {beats})", flush=True)
    
    metrics.inc("messages_done", state.done)
    runlog.event("produce_done", done=state.done, fail=state.fail, todo=len(todo),
                 progress=_progress.summary() if _progress else {})
    print(f"\n{'='*60}", flush=True)
    print(f"=== ФАЗА ПРОИЗВОДСТВА: завершена ===", flush=True)
    print(f"=== сообщений={state.done} ошибок={state.fail} ===", flush=True)
    print(f"{'='*60}\n", flush=True)
    print(f"ПРОИЗВОДСТВО готово: сообщений={state.done} ошибок={state.fail}", flush=True)
    # 🔴 что перепрогонять после починки роутера (локальная модель на тексте галлюцинирует)
    report_degraded_messages()
    # время КАЖДОГО сообщения, от самых долгих — по нему видно, что чинить: модель,
    # очередь на LM или разброс вложений
    if _progress:
        _progress.report_slowest()
        runlog.event("produce_timings", **_progress.summary())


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
    forecast = target is None and pct is None and stop is None and price is not None
    if forecast:
        # Дизайн «Числа, которых нет в источнике, считаются сами» (strategy.md §1.0):
        # в источнике нет ни одного числа (только взгляд/объёмы/новость) — вместо пропуска
        # сигнала в TARGETS пишем ПРОГНОЗ на год от даты новости: таргет прогноза = текущая
        # цена, стоп — по правилу владельца, горизонт — год от даты новости (`_dates`
        # без горизонта считает 365 дней).
        entries.append((price, tgt_color, ds, de, f"{sid} прогноз_на_год"))
        how.append(f"таргет {price} прогноз_на_год от даты новости {s.get('date')}")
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
    elif target is not None or pct is not None or forecast:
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
    _plate(name, ticker, price if forecast else target, stop, price, s.get("date"),
           in_portfolio(ticker), added, flag, "; ".join(how))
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
                dates, _mat, _fv, _est = bc.coupon_schedule(secid, info, today)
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
