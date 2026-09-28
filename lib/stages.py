"""Стадии пайплайна: STAGE 1 (агент+судья по сообщениям), STAGE 2b (облигации), STAGE 2 (таргеты).
Порядок вызова: сначала bonds, потом акции (правило bond-check/AGENTS.md).
STAGE 1 работает в MAX_AGENTS потоков: текст уходит на OmniRouter (параллельно
можно), зрение — на LM Studio строго по очереди (лок внутри llm.llm_chat); PDF с
текстовым слоем до LM вообще не доходят."""
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from instruments import INSTRUMENT_MAP, in_portfolio
from . import agent, attachments, config, fslock, metrics, prices, targets, tickers, working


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
    """Одно сообщение целиком: вложение -> агент -> судья -> коммит. Возвращает 'done'|'skip'|'fail'."""
    print(f"[{idx}/{total}] msg_id={msg['id']} ({msg['date']})", flush=True)
    try:
        att_text = _attachment_text(msg) if msg["attachments"] else ""
        combined = (msg["text"] + "\n\n" + att_text).strip()
        if not combined:
            return "skip"
        with metrics.span("message_total"):
            extraction = agent.extract_signals(msg["id"], msg["text"], att_text)
            empty = not extraction.get("signals") and not extraction.get("bonds")
            if empty:
                # судья ~95с против ~3с у агента, и тратить его на «тут ничего нет»
                # смысла мало: проверять нечего. 🔴 Риск: если агент ПРОПУСТИЛ тикер,
                # судья его уже не догонит — на пустых сообщениях он не думает вовсе.
                metrics.inc("judge_skipped_empty")
                verified, final, problems = True, extraction, []
            else:
                verified, final, problems = agent.judge_extraction(
                    msg["text"], att_text, extraction)
            nsig, nbond = working.commit(msg["id"], msg["date"], final, msg["source"], verified)
        print(f"    ✓ verified={verified}  сигналов={nsig}  облигаций={nbond}", flush=True)
        for p in problems:
            print(f"      [судья] {p}", flush=True)
        if not verified:
            metrics.inc("messages_committed_unverified")
        return "done"
    except Exception as e:
        metrics.inc("messages_failed")
        print(f"    ✗ msg_id={msg['id']}: агент/судья не справились — {e}", flush=True)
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
            if working.is_processed(msg["id"]):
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


# ---------------------------------------------------------------- STAGE 2: таргеты
def run_targets_stage():
    print("\n=== STAGE 2: обработка тикеров из working.json ===", flush=True)
    with metrics.span("stage2"):
        data = working.load()
        # lock_timeout тоже повторяем: запись в TARGETS не состоялась, притворяться,
        # что сигнал обработан, незачем — иначе уровень теряется молча
        pending = [s for s in data["signals"]
                   if s.get("status") in ("pending", "lock_timeout")]
        if not pending:
            print("Нет незакрытых сигналов.", flush=True)
            return
        prev_ticker = None
        for idx, s in enumerate(pending, 1):
            try:
                prev_ticker = _process_signal(idx, len(pending), s, prev_ticker)
            except Exception as e:
                metrics.inc("stage2_signal_errors")
                print(f"  [{idx}/{len(pending)}] ✗ {s.get('sid')}: {type(e).__name__}: {e}",
                      flush=True)


def _process_signal(idx, total, s, prev_ticker):
    """Один сигнал: резолв -> цена -> уровни в TARGETS. Возвращает предыдущий тикер
    (нужен, чтобы выдерживать паузу между запросами цен)."""
    sid = s.get("sid")
    ticker, reason = _resolve_ticker(s)
    if not ticker:
        metrics.inc("tickers_unresolved")
        print(f"  [{idx}/{total}] [?] тикер не определён ({reason}): "
              f"'{s.get('name')}' / код '{s.get('ticker')}'", flush=True)
        working.mark_signal_processed(sid, "unresolved",
                                     msg_id=s.get("msg_id"), ticker=s.get("ticker"))
        return prev_ticker
    if not s.get("verified"):
        # вчерашние непроверенные записи (судья не смог / падение на LM) в живые
        # файлы индикаторов не идут: пусть человек решит, досматривать или выбросить
        metrics.inc("unverified_not_applied")
        print(f"  [{idx}/{total}] [!] {s.get('name')}: verified=false — в TARGETS не пишу, "
              f"статус unverified", flush=True)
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
    _plate(name, ticker, target, stop, price, s.get("date"), in_portfolio(ticker), added,
           flag, "; ".join(how))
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
            subprocess.run([sys.executable, "bond_coupons.py", "--week"],
                           cwd=config.ROOT, timeout=600)
        except Exception as e:
            metrics.inc("bond_coupons_failures")
            print(f"bond_coupons.py не отработал: {e}", flush=True)
