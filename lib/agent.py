"""Агент-извлекатель и судья + кэш сырых ответов агента.

Текст (агент и судья) идёт через llm.text_chat — по умолчанию на OmniRouter,
распознавание картинок (и PDF без текстового слоя) остаётся на LM Studio
(llm.llm_chat в attachments).
Разделение ролей: агент спешит (размышление выключено — оно давало петли без JSON),
судья думает (размышление включено всегда, модель своя — config.OMNI_JUDGE_MODEL)
и его ответ финальный: если судья не согласен, в working.json уходит corrected судьи,
а не ответ агента. Пустые извлечения судья не видят вовсе — их отсекает stages.
Фолбэк-режим: каждый этап до MAX_LM_ATTEMPTS попыток; при полном провале судьи
запись всё равно коммитится, но с verified=false (не блокируем пайплайн).
Кэш temp/agent_raw/<msg_id>_<hash>.json позволяет при рестарте не гонять
агент заново, если он уже дал валидный JSON (хеш текста — защита от протухания).

Каждый живой ответ модели ложится в журнал прогона (lib/runlog): сырой текст без
обрезки, чем он распарсился, чем закончилась гонка и что перетёр судья. Кэш — для
скорости, журнал — для разбора «что работает, а что нет» (python -m lib.replay)."""
import hashlib
import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from . import config, laya, llm, metrics, runlog

EXTRACT_PROMPT = """Ты — агент-аналитик торговых сигналов Московской биржи (MOEX).
Ниже текст сообщения и (возможно) распознанный текст вложения (фото/PDF).
Извлеки ВСЕ торговые сигналы по АКЦИЯМ и ВСЕ упоминания ОБЛИГАЦИЙ.

Верни СТРОГО JSON без пояснений по схеме:
{
  "signals": [
    {
      "name": "<название компании>",
      "ticker": "<тикер MOEX, напр. SBER/GAZP, или пустая строка если не уверен>",
      "target": <число — целевая цена в рублях, или null>,
      "target_pct": <число — потенциал/апсайд в процентах, или null>,
      "direction": "long" либо "short",
      "stop": <число — стоп-лосс в рублях, или null>,
      "horizon": "<горизонт прогноза: '12 месяцев','3-4 недели','год' или null>",
      "dividend": <число — дивиденд на акцию в рублях, или null>,
      "quote": "<короткая цитата из источника, где есть цифра таргета>"
    }
  ],
  "bonds": [
    {"name": "<название облигации/ОФЗ>", "isin": "<RU000... или пустая строка>", "coupon_note": "<купон/доходность из текста>"}
  ]
}

ПРАВИЛА:
- target указывай ТОЛЬКО если число есть в тексте/вложении. Не выдумывай. Иначе null.
- 🔴 target_pct — ТОЛЬКО forward-looking апсайд/даунсайд к ЦЕЛЕВОЙ ЦЕНЕ: «может
  вырасти на X%», «потенциал X%», «цель +X% от текущей». НЕ клади в target_pct
  любое другое число в процентах: «опережает/отстаёт от индекса/сектора на X%»,
  «упал/вырос/подорожал на X% за день/неделю/год», «волатильность X%», «доходность
  X% годовых», «дивдоходность X%», «AI повысил привлекательность» и т.п. — всё это
  ОТСЧЁТНЫЕ/КОММЕНТАРНЫЕ проценты, в таргете им делать нечего: ставь target_pct=null.
  Если в источнике нет явного «+X% к цене/таргету», а есть только описание
 прошлого движения или опережения/отставания сектора — это НЕ сигнал с процентом.
- direction = "short" если речь о продаже/шорте/снижении, иначе "long".
- ticker оставляй пустым, если НЕ уверен в коде MOEX — название в name решит задачу.
- НЕ ПРИДУМЫВАЙ ticker: код допустим только если он прямо написан в тексте или вложении
  (напр. «IRAO», «#X5», «DOMRF»). Нет кода в источнике — пустая строка. Выдуманный код
  («X5G», «DOMR.MF», «YGK») опаснее пустого: по нему пишется файл таргетов.
- Любое упоминание «облигация», «ОФЗ», «купон», «флоатер», «доходность к погашению» — в блок bonds.
- Если сигналов нет — верни пустые списки."""

JUDGE_PROMPT = """Ты — судья. Твой ответ ФИНАЛЬНЫЙ: то, что вернёт ты, пайплайн и положит
в working.json — ответ агента ниже это только черновик, которому нельзя доверять.
Дано: ОРИГИНАЛ сообщения, РАСПОЗНАННОЕ ВЛОЖЕНИЕ и РЕЗУЛЬТАТ агента (JSON).
Сначала подумай и сверь каждое число с оригиналом, потом верни JSON.

Проверь строго:
1. Не пропущен ли ни один тикер/таргет/процент из оригинала или вложения.
2. Все ли числа (target, stop, target_pct) реально присутствуют в источнике (нет галлюцинаций).
3. Все ли облигации/ОФЗ/купоны попали в bonds.
4. Не перепутано ли: long/short, проценты с рублями, дивиденд с таргетом, дата сообщения.
5. 🔴 target_pct обязан быть forward-looking апсайдом: если рядом с процентом в
   источнике нет слов «может вырасти», «+X% к цене/таргету», «потенциал», «цель
   роста», а есть только описание прошлого движения или относительного сравнения
   («опережает/отстаёт индекс/сектор на X%», «упал/вырос за день на X%»,
   «волатильность X%», «доходность X% годовых», «AI повысил привлекательность»)
   — это НЕ апсайд, обнуляй target_pct в corrected. Если из-за этого сигнал остаётся
   без всякого уровня (target=null, target_pct=null, stop=null), направление тоже ставь в
   neutral — сообщение просто комментирует бумагу, а не предлагает сделку.
6. 🔴 Ticker в corrected обязан совпадать с реальным названием компании: не пиши GMKN
   для Полюса, SBER для ВТБ и т.п. Если сам не уверен — оставь ticker пустым, не
   выдумывай.

Верни СТРОГО один JSON-объект. Поля: verified (только true или только false), problems (список строк), corrected (объект со списочными полями signals и bonds).
Примеры правильного ответа:
{{"verified": true, "problems": [], "corrected": {{}}}}
{{"verified": false, "problems": ["пропущен таргет 2.86 у Интер РАО"], "corrected": {{"signals": [{{"name": "Интер РАО", "ticker": "IRAO", "target": 2.86, "target_pct": null, "direction": "long", "stop": null, "horizon": "12 месяцев", "dividend": null, "quote": "..."}}], "bonds": []}}}}
- Если всё корректно: verified=true, corrected — пустой объект (ничего не дописывай «на всякий случай»).
- Если есть ошибки/пропуски/лишнее: verified=false и в corrected положи ИСПРАВЛЕННОЕ ПОЛНОЕ
  извлечение по той же схеме, что и агент (сохрани верные записи, добавь пропущенные, убери выдуманные).
  Пустой corrected при verified=false — противоречие: раз не согласен, покажи финальный вариант.
- Числа сверяй по ОРИГИНАЛУ и ВЛОЖЕНИЮ, а не по ответу агента. В corrected не сокращай списки
  без причины: финальный ответ обязан быть полным, а не только «исправленными строками».


ОРИГИНАЛ СООБЩЕНИЯ:
{message}

РАСПОЗНАННОЕ ВЛОЖЕНИЕ:
{attachment}

РЕЗУЛЬТАТ АГЕНТА:
{extraction}"""


def _is_omni():
    return config.TEXT_BACKEND == "omni" and bool(config.OMNI_KEY)


def _backend_sig(degraded=False):
    """Подпись текстового бэкенда для кэша: сменили модель/бэкенд — старые ответы
    не переиспользуются, иначе новый анализатор нельзя ни протестировать, ни прогреть.
    Скобок/слешей в имени быть не должно: id вида 'auto/tools' без санитайзера
    превращался в путь temp/agent_raw/..._omni_auto/tools_*.json (несуществующая папка).
    🔴 `degraded` — ответ снят ЛОКАЛЬНОЙ моделью, потому что роутер был мёртв. Без
    метки всё разваливалось в тихую порчу кэша (замер 13.10): подпись строится из config,
    а не из фактически ответившего сервера, поэтому галлюцинация qwen3.6 ложилась в файл
    с именем «omni_auto-tools» и после починки роутера переиспользовалась как его
    вердикт — то есть перепрогон ничего не перепрогонял, а AGENTS.md советует сверять по
    нему бэкенд. Теперь healthy-прогон никогда не читает lmfb-файл."""
    sig = f"omni:{config.OMNI_MODEL}" if _is_omni() else f"lm:{config.MODEL_PRIMARY}"
    # 🔴 режим размышления LM — тоже часть подписи (замер 21.10): ответ, снятый с
    # thinking (обрванный ход мыслей вместо формата), и ответ без него — РАЗНЫЕ вердикты.
    # Без этого переключение LM_REASONING_EFFORT не прогревало бы кэш заново, а старые
    # укороченные ответы продолжали бы притворяться свежими. Касается только тех ответов,
    # которые реально снимает LM: текст на роутере или помеченный lmfb.
    if degraded or not _is_omni():
        sig += f"|re:{config.LM_REASONING_EFFORT or 'think'}"
    if degraded:
        sig += "|lmfb"
    return re.sub(r"[^0-9A-Za-z._-]", "_", sig)


def _text_degraded():
    """Прогноз перед вызовом: при живом TEXT_BACKEND=omni и открытом автомате ответ
    гарантированно снимет локальная модель (т.е. кэш надо искать/писать отдельно)."""
    return _is_omni() and llm.omni_dead()


def _answer_degraded():
    """Постфактум: кем РЕАЛЬНО был снят последний текстовый ответ этой нити."""
    if llm.last_text_backend() is None:
        return _text_degraded()          # вызова ещё не было — берём прогноз
    return llm.text_was_local_fallback()


def _judge_sig(degraded=False):
    """Подпись судьи — отдельная: у него своя модель и свой режим размышления.
    Без неё вердикты, снятые с другим флагом thinking, притворялись бы свежими
    и переживали перезапуск с новым судьёй."""
    model = (config.OMNI_JUDGE_MODEL or config.OMNI_MODEL) if _is_omni() else config.MODEL_PRIMARY
    think = "nothink" if config.JUDGE_DISABLE_THINKING else "think"
    return f"{_backend_sig(degraded)}_judge-{re.sub(r'[^0-9A-Za-z._-]', '_', model)}_{think}"


def _raw_cache_path(msg_id, message_text, attachment_text, degraded=False):
    # в хеш входит промпт: поменяли формулировку — старый ответ не должен делать вид, что он свежий
    h = hashlib.sha1((EXTRACT_PROMPT + "\n" + _backend_sig(degraded) + "\n" + message_text + "\n"
                      + attachment_text).encode("utf-8")).hexdigest()[:12]
    return os.path.join(config.AGENT_RAW_DIR, f"{msg_id}_{_backend_sig(degraded)}_{h}.json")


def extract_signals(msg_id, message_text, attachment_text=""):
    """Агент-извлекатель с кэшем. Возвращает {'signals': [...], 'bonds': [...]}.
    Ветка старого JSON-агента: живёт она или кэш — видно в журнале (event agent_json).
    🔴 Кэш раздельный по ФАКТИЧЕСКОМУ бэкенду: ответ локальной модели, снятый пока
    роутер был мёртв, не имеет права притворяться вердиктом OmniRouter (галлюцинации
    переживают починку — см. _backend_sig)."""
    degraded = _text_degraded()
    cache = _raw_cache_path(msg_id, message_text, attachment_text, degraded=degraded)
    if os.path.exists(cache):
        try:
            with open(cache, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data.get("signals"), list) and isinstance(data.get("bonds"), list):
                metrics.inc("agent_raw_cache_hits")
                if degraded:
                    metrics.inc("agent_raw_cache_hits_degraded")
                runlog.event("agent_json", source="cache", backend=_backend_sig(degraded),
                             degraded=degraded,
                             cache=os.path.basename(cache),
                             n_signals=len(data["signals"]), n_bonds=len(data["bonds"]),
                             extraction=data)
                return data
        except Exception:
            pass

    content = (
        f"ТЕКСТ СООБЩЕНИЯ:\n{message_text}\n\n"
        f"РАСПОЗНАННЫЙ ТЕКСТ ВЛОЖЕНИЯ (фото/PDF):\n{attachment_text or '(нет вложения)'}\n\n"
        f"{EXTRACT_PROMPT}"
    )
    last_err = None
    raw = None
    # 🔴 ТОЙ ЖЕ ПРИРОДЫ ДЫРА, ЧТО И У СУДЬИ (замер 13.10, logs/run_20261013_162933:
    # одна фаза жевала 668с): MAX_LM_ATTEMPTS — потолок ПОПЫТОК, а не времени, поэтому
    # без бюджета сообщение теоретически стоит attempts × (OMNI_READ_TIMEOUT × удары +
    # LM_TOTAL_BUDGET) и держит рабочий слот. Laya/гонка ограничены RACE_TIMEOUT, а этот
    # старый путь не был ограничен ничем.
    t_agent = time.perf_counter()
    tries = 0                       # попыток РЕАЛЬНО сделано (бюджет может оборвать раньше)
    with metrics.span("agent_extract"):
        for attempt in range(config.MAX_LM_ATTEMPTS):
            left = (config.AGENT_BUDGET_SEC - (time.perf_counter() - t_agent)
                    if config.AGENT_BUDGET_SEC and config.AGENT_BUDGET_SEC > 0 else None)
            if left is not None and left <= 0:
                last_err = (f"бюджет извлечения AGENT_BUDGET_SEC={config.AGENT_BUDGET_SEC}с "
                            f"исчерпан (попыток потрачено {attempt}/"
                            f"{config.MAX_LM_ATTEMPTS})")
                metrics.inc("agent_budget_exhausted")
                print(f"    [агент] ⏳ {last_err}", flush=True)
                runlog.event("agent_budget", attempts=attempt,
                             budget_sec=config.AGENT_BUDGET_SEC,
                             elapsed_sec=round(time.perf_counter() - t_agent, 1),
                             note="настенный бюджет извлечения исчерпан, попытки прекращены")
                break
            tries += 1
            try:
                raw = llm.text_chat(content, max_tokens=2000, budget_sec=left)
                data = llm.extract_json(raw)
                if not isinstance(data.get("signals"), list) or not isinstance(data.get("bonds"), list):
                    raise ValueError("схема JSON неполная")
                # кэш пишем по ФАКТИЧЕСКИ ответившему бэкенду: прогноз мог разойтись с
                # реальностью (роутер умер посреди вызова или, наоборот, ожил)
                used_degraded = _answer_degraded()
                cache_w = (cache if used_degraded == degraded else
                           _raw_cache_path(msg_id, message_text, attachment_text,
                                           degraded=used_degraded))
                if used_degraded:
                    metrics.inc("agent_answers_from_local_model")
                    print(f"    [кэш] ⚠ msg={msg_id}: текст снят ЛОКАЛЬНОЙ моделью "
                          f"(роутер мёртв) — вердикт помечен lmfb, после починки "
                          f"роутера его надо перепрогнать", flush=True)
                _write_json(cache_w, data)      # кэш — не причина терять хороший ответ
                runlog.raw(_backend_sig(used_degraded), msg_id, raw, parsed_ok=True,
                           stage="agent_json", attempt=attempt + 1,
                           model=config.OMNI_MODEL if (_is_omni() and not used_degraded)
                           else config.MODEL_PRIMARY)
                runlog.event("agent_json", source="live", backend=_backend_sig(used_degraded),
                             degraded=used_degraded, actual_backend=llm.last_text_backend(),
                             cache=os.path.basename(cache_w), attempt=attempt + 1,
                             n_signals=len(data["signals"]), n_bonds=len(data["bonds"]),
                             extraction=data)
                return data
            except Exception as e:
                last_err = e
                runlog.raw(_backend_sig(), msg_id, raw, parsed_ok=False,
                           stage="agent_json", attempt=attempt + 1,
                           error=f"{type(e).__name__}: {e}")
    runlog.event("agent_json_failed", backend=_backend_sig(),
                 attempts=config.MAX_LM_ATTEMPTS, attempts_used=tries,
                 budget_sec=config.AGENT_BUDGET_SEC,
                 elapsed_sec=round(time.perf_counter() - t_agent, 1),
                 error=str(last_err))
    raise RuntimeError(f"агент не дал валидный JSON за {tries}/{config.MAX_LM_ATTEMPTS} "
                      f"попыток: {last_err}")


def _judge_cache_path(message_text, attachment_text, extraction, degraded=False):
    h = hashlib.sha1((JUDGE_PROMPT + "\n" + _judge_sig(degraded) + "\n" + message_text + "\n"
                      + attachment_text + "\n"
                      + json.dumps(extraction, ensure_ascii=False, sort_keys=True))
                      .encode("utf-8")).hexdigest()[:12]
    return os.path.join(config.AGENT_RAW_DIR, f"judge_{_judge_sig(degraded)}_{h}.json")


def _entry_key(item):
    """Ключ записи для сравнения «что именно поправил судья»: тикер, а для облигаций — название."""
    return ((item.get("ticker") or "").strip().upper()
            or (item.get("name") or "").strip().lower())


def _diff_items(agent_items, judge_items, what):
    """Список строк-различий ответа судьи с ответом агента; [] если всё совпало."""
    a = {_entry_key(x): x for x in (agent_items or []) if isinstance(x, dict)}
    j = {_entry_key(x): x for x in (judge_items or []) if isinstance(x, dict)}
    lines = []
    for key in j:
        if key not in a:
            lines.append(f"добавлено судьёй: {what} {key or j[key].get('name')}")
            continue
        changes = []
        for field in ("name", "ticker", "target", "target_pct", "stop",
                      "dividend", "direction", "horizon", "isin", "coupon_note"):
            if j[key].get(field) != a[key].get(field):
                changes.append(f"{field}: {a[key].get(field)} -> {j[key].get(field)}")
        if changes:
            lines.append(f"поправлено: {what} {key} — " + ", ".join(changes))
    for key in a:
        if key not in j:
            lines.append(f"убрано судьёй (счёл лишним): {what} {key or a[key].get('name')}")
    return lines


def _diff_extraction(agent_out, judge_out):
    return (_diff_items(agent_out.get("signals"), judge_out.get("signals"), "сигнал")
            + _diff_items(agent_out.get("bonds"), judge_out.get("bonds"), "облигация"))


def _report_judge(extraction, final):
    """Голос судьи должен быть виден: чем именно он перетёр агента.
    Иначе «финальный ответ судьи» превращается в тихую подмену чисел.
    Свой список problems печатает stages (там разбор построчно).
    Тот же diff ложится в журнал прогоном — ретроспектива правок без консоли."""
    if extraction is final or extraction == final:
        return []
    lines = _diff_extraction(extraction, final) or ["правок нет: итог судьи совпадает с ответом агента"]
    for line in lines:
        print(f"    [судья] {line}", flush=True)
    runlog.event("judge_diff", diffs=lines)
    return lines


def judge_extraction(message_text, attachment_text, extraction):
    """Судья — последняя инстанция. Возвращает (verified: bool, final_extraction: dict,
    problems: list). final_extraction — ответ агента, если судья не нашёл ни одной
    правки, и corrected судьи, если нашёл (проверка размышлением, не по формальному
    verified).
    🔴 Как и агент, судья кэширует раздельно по ФАКТИЧЕСКОМУ бэкенду: вердикт локальной
    модели (галлюцинации на тексте) не переживает починку роутера под видом omni-вердикта."""
    degraded = _text_degraded()
    cache = _judge_cache_path(message_text, attachment_text, extraction, degraded=degraded)
    if os.path.exists(cache):
        try:
            with open(cache, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data.get("extraction"), dict):
                verified = bool(data.get("verified"))
                problems = data.get("problems") or []
                if not verified and not problems:
                    verified = True      # та же норма, что и для свежего ответа судьи
                metrics.inc("judge_cache_hits")
                if degraded:
                    metrics.inc("judge_cache_hits_degraded")
                diffs = _report_judge(data.get("agent") or extraction, data["extraction"])
                runlog.event("judge", source="cache", verified=verified, degraded=degraded,
                             problems=problems, corrections=bool(diffs),
                             cache=os.path.basename(cache),
                             n_signals=len(data["extraction"].get("signals") or []),
                             n_bonds=len(data["extraction"].get("bonds") or []),
                             final=data["extraction"])
                return verified, data["extraction"], problems
        except Exception:
            pass

    content = JUDGE_PROMPT.format(
        message=message_text,
        attachment=(attachment_text or "(нет)"),
        extraction=json.dumps(extraction, ensure_ascii=False),
    )
    last_err = None
    raw = None
    # 🔴 НАСТЕННЫЙ БЮДЖЕТ СУДЬИ (замер 13.10, logs/run_20261013_162933): msg 2912 висел
    # в фазе «судья» 668с и не заканчивался. JUDGE_MAX_ATTEMPTS от этого не защищает: это
    # потолок ПОПЫТОК, а не времени, а одна попытка = удары в OmniRouter по
    # OMNI_READ_TIMEOUT + фолбэк на LM Studio по LM_TOTAL_BUDGET. Слот воркера всё это
    # время занят, и при MAX_AGENTS=2 половина производства стоит. Потолок попыток
    # остаётся потолком попыток, а время теперь ограничивает JUDGE_BUDGET_SEC.
    t_judge = time.perf_counter()
    tries = 0                       # сколько попыток РЕАЛЬНО сделали (бюджет может оборвать раньше)
    with metrics.span("judge"):
        for attempt in range(config.JUDGE_MAX_ATTEMPTS):
            left = (config.JUDGE_BUDGET_SEC - (time.perf_counter() - t_judge)
                    if config.JUDGE_BUDGET_SEC and config.JUDGE_BUDGET_SEC > 0 else None)
            if left is not None and left <= 0:
                last_err = (f"бюджет судьи JUDGE_BUDGET_SEC={config.JUDGE_BUDGET_SEC}с "
                            f"исчерпан (попыток потрачено {attempt}/"
                            f"{config.JUDGE_MAX_ATTEMPTS})")
                metrics.inc("judge_budget_exhausted")
                print(f"    [судья] ⏳ {last_err} — вердикт снимается как «не проверено», "
                      "в TARGETS такое не уходит", flush=True)
                runlog.event("judge_budget", attempts=attempt,
                             budget_sec=config.JUDGE_BUDGET_SEC,
                             elapsed_sec=round(time.perf_counter() - t_judge, 1),
                             note="настенный бюджет судьи исчерпан, попытки прекращены")
                break
            tries += 1
            try:
                # судья — дешёвый быстрый режим по умолчанию (auto/tools, thinking выключен):
                # он проверяет формат и числа, а не рассуждает. Флаг и модель — из config,
                # меняются в .env без правки кода
                raw = llm.text_chat(content, max_tokens=config.JUDGE_MAX_TOKENS,
                                    model=config.OMNI_JUDGE_MODEL or None,
                                    disable_thinking=config.JUDGE_DISABLE_THINKING,
                                    budget_sec=left)
                data = llm.extract_json(raw)
                # вердикт пишем в кэш ТОГО бэкенда, который реально ответил
                used_degraded = _answer_degraded()
                cache_w = (cache if used_degraded == degraded else
                           _judge_cache_path(message_text, attachment_text, extraction,
                                            degraded=used_degraded))
                if used_degraded:
                    metrics.inc("judge_verdicts_from_local_model")
                runlog.raw(_judge_sig(used_degraded), None, raw, parsed_ok=True, stage="judge",
                           attempt=attempt + 1,
                           model=config.OMNI_JUDGE_MODEL
                           if (_is_omni() and not used_degraded) else config.MODEL_PRIMARY)
                # §3.1: знаменатель отношения правок. Считаем только ЖИВОЙ вердикт — ветка
                # с кэша выходит выше по циклу и не плодит повтор; judge_failures (вердикта
                # нет) сюда не попадает. числитель judge_corrections_applied — тоже только
                # живой путь, поэтому дробь корректна на одном и том же множестве вызовов.
                metrics.inc("judge_calls")
                verified = bool(data.get("verified"))
                problems = data.get("problems") or []
                corrected = data.get("corrected") or {}
                has_fix = bool(corrected.get("signals") or corrected.get("bonds"))
                # модели часто дают противоречивый ответ: verified=false при пустых
                # problems и пустом corrected. Конкретной претензии нет -> считаем принятым.
                if not verified and not problems and not has_fix:
                    metrics.inc("judge_inconsistent_accepted")
                    verified = True
                if not has_fix:
                    _write_cache(cache_w, verified, extraction, problems, agent_out=extraction)
                    runlog.event("judge", source="live", verified=verified, problems=problems,
                                 degraded=used_degraded, actual_backend=llm.last_text_backend(),
                                 corrections=False, attempt=attempt + 1,
                                 n_signals=len(extraction.get("signals") or []),
                                 n_bonds=len(extraction.get("bonds") or []), final=extraction)
                    return verified, extraction, problems
                # финальное слово за судьёй: его corrected идёт в working.json даже
                # когда он формально написал verified=true (некоторые правят молча)
                merged = {
                    "signals": corrected.get("signals", extraction.get("signals", [])),
                    "bonds": corrected.get("bonds", extraction.get("bonds", [])),
                }
                if merged == extraction:
                    # модели часто пересказывают ответ агента целиком в corrected без
                    # изменений: это не правка, не надо плодить метрику и лишнюю копию
                    _write_cache(cache_w, verified, extraction, problems, agent_out=extraction)
                    runlog.event("judge", source="live", verified=verified, problems=problems,
                                 degraded=used_degraded, corrections=False, restated=True,
                                 attempt=attempt + 1, final=extraction)
                    return verified, extraction, problems
                metrics.inc("judge_corrections_applied")
                if verified:
                    metrics.inc("judge_verified_but_corrected")
                diffs = _report_judge(extraction, merged)
                # данные — итог судьи, поэтому проверено: верно; его problems видны рядом
                _write_cache(cache_w, True, merged, problems, agent_out=extraction)
                runlog.event("judge", source="live", verified=True, problems=problems,
                             degraded=used_degraded, corrections=True, attempt=attempt + 1,
                             diffs=diffs,
                             n_signals=len(merged.get("signals") or []),
                             n_bonds=len(merged.get("bonds") or []),
                             agent=extraction, final=merged)
                return True, merged, problems
            except Exception as e:
                last_err = e
                runlog.raw(_judge_sig(degraded), None, raw, parsed_ok=False, stage="judge",
                           attempt=attempt + 1, error=f"{type(e).__name__}: {e}")
    # судья не смог дать валидный ответ — не блокируем пайплайн, фиксируем как непроверенный
    metrics.inc("judge_failures")
    # «исчерпал N попыток» было бы неправдой, когда цикл оборвал бюджет: важно различать
    # «потолок попыток» и «кончилось время» — чинят они разные вещи.
    why = ("настенный бюджет" if "бюджет" in str(last_err or "")
           else f"потолок попыток {config.JUDGE_MAX_ATTEMPTS}")
    print(f"    [судья] {tries}/{config.JUDGE_MAX_ATTEMPTS} попыток, причина остановки: "
          f"{why} ({last_err}), помечаю verified=false", flush=True)
    runlog.event("judge_failed", attempts=config.JUDGE_MAX_ATTEMPTS,
                 attempts_used=tries, stop_reason=why, verified=False,
                 degraded=degraded, error=str(last_err),
                 budget_sec=config.JUDGE_BUDGET_SEC,
                 elapsed_sec=round(time.perf_counter() - t_judge, 1), agent=extraction)
    return False, extraction, [f"судья не дал валидный JSON: {last_err}"]


def _write_json(path, data):
    """Запись кэша с защитой: сбой диска/имени файла не должен ломать прогон."""
    try:
        os.makedirs(config.AGENT_RAW_DIR, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        metrics.inc("agent_cache_write_errors")
        print(f"    [кэш] не записался {os.path.basename(path)}: {type(e).__name__}: {e}", flush=True)


def _write_cache(path, verified, extraction, problems, agent_out=None):
    """Кэш вердикта судьи. Держим и исходный ответ агента (`agent`), чтобы при
    повторном прогоне снова показать, что именно судья перетёр, а не молча отдать итог."""
    _write_json(path, {"verified": verified, "problems": problems,
                       "extraction": extraction, "agent": agent_out})


# ============================================================ LAYA + RACE + TEXT
# Бенчмарк 30.09 (temp/bench_log.txt): qwen3.6 даёт валидный JSON лишь в 2/10 (остальные
# «нет/незакрытый/неполный JSON»), Omni жив, но ложился на 300с в 2/10. Поэтому текст
# сообщения гонится НА ГОНКЕ (qwen3.6 vs Omni, кто первый даст валидный по ФОРМАТУ ответ),
# формат — ТЕКСТ (не JSON), а быстрый decision-слой (есть ли облигации/акции, сколько
# бумаг) снимает с дорогой генерации то, что умеет однотактовый классификатор Laya.
from concurrent.futures import TimeoutError as FuturesTimeout

# Формат ответа извлекающей ветки (НЕ JSON — qwen3.6 JSON не варит). «Обоснование» —
# сливное окно для болтовни модели: пусть выговорится, в таргеты эти токены не идут.
# 🔴 Без угловых скобок-заглушек: qwen3.6 при temperature=0 охотно копирует их дословно
# («Бумага: <название или тикер>») — подсказки даны словами, а парсер всё равно отклоняет
# любой ответ со скобками (см. parse_race_answer).
RACE_PROMPT = """Ты — аналитик сигналов Московской биржи. Из сообщения ниже вытащи
ОДНУ главную бумагу (акцию). Ответ — ровно эти 5 строк. НЕ JSON. После двоеточия пиши
только реальные данные из сообщения, без пояснений и угловых скобок.

Бумага: название компании-эмитента или её тикер — слово в слово как в сообщении
Цена: целевая цена в рублях из сообщения, иначе слово нет
Потенциал роста: forward-looking апсайд в процентах к ЦЕЛЕВОЙ ЦЕНЕ (например
«+15%», «может вырасти на 20»); при любом другом проценте — пиши нет
Горизонт: один из 1 месяц, 3 месяца, полгода, год — или не указано
Обоснование: короткий свободный комментарий

ПРАВИЛА:
- Имя бумаги и числа бери только из сообщения; не переноси сюда ничего из этой инструкции.
- В строке «Бумага» стоит только название компании или тикер — не служебное слово.
- Если в сообщении НЕСКОЛЬКО разных бумаг — в строке «Бумага» напиши слово несколько.
- Если акций в сообщении нет (только облигации/ОФЗ/купон или ничего про акции) — в
  строке «Бумага» напиши слово нет.
- Чисел нет в сообщении — пиши нет, не выдумывай.
- 🔴 «Потенциал роста» — это НЕ ЛЮБОЙ процент. Пиши в него число ТОЛЬКО если в
  тексте есть явный forward-looking: «+X% к цене», «цель — рост на X%», «может
  вырасти на X%», «потенциал X%». Проценты из ОТСЧЁТНЫХ/КОММЕНТАРНЫХ фраз —
  «опережает/отстаёт индекс/сектор на X%», «упал/вырос за день/неделю на X%»,
  «волатильность X%», «доходность X% годовых», «дивдоходность X%», «AI повысил
  привлекательность», «изменение настроения с бычьего на медвежье» — это НЕ
  потенциал роста, в строке «Потенциал роста» должен быть «нет».
- Направление: если речь о продаже/шорте — начни «Обоснование» со слова ШОРТ."""

# Быстрый вызов только за облигациями (bond-ветка): названия + ISIN построчно.
# 🔴 ПОДХОД «работаю с тем что есть» (замер 13.10/14.10): на LM Studio qwen3.6
# НЕ ОТКЛЮЧИТЬ от размышления — проба перебором (chat_template_kwargs,
# template_kwargs, /no_think в system и в user, stream) оставила content пустым во
# всех случаях, модель всё равно думает в reasoning_content. Поэтому НЕ боремся с
# thinking, а СТРОИМ ПРОМПТ ТАК, чтобы размышление ЗАКАНЧИВАЛОСЬ списком облигаций —
# извлечение становится результатом размышления, а llm._lm_request (content or
# reasoning) и парсер ниже вытаскивают этот список из текста.
# 🔴 БЕЗ конкретного ПРИМЕРА с реальным тикером: qwen3.6 КОПИРУЕТ значения примера в
# чужое сообщение (тот же pitfall, что в select_prompt_variant) — «ОФЗ 26242» в примере
# заставлял модель выдавать его там, где облигации нет. Строку формата оставляем с
# угловыми скобками-плейсхолдерами: модель эхо-цитит их в размышлении, но парсер
# ОТБРАСЫВАЕТ любое значение с '<'/'>'/'…' (реальные названия облигаций их не содержат).
BONDS_PROMPT = """Задача: выписать из ТЕКСТА ниже все ОБЛИГАЦИИ (ОФЗ, ГЗО, корпоративные,
флоатеры, любые купонные бумаги). Кратко определи, какие бумаги упомянуты ЯВНО, и сразу
выведи их списком — этот список и есть ответ; не перепроверяй его по кругу.

Список облигаций — КАЖДАЯ отдельной строкой:
Облигация: <название> | ISIN: <RU000... или нет> | Купон: <значение или нет>
Если облигаций нет — ровно одной строкой: Облигация: нет
Названия и числа бери ТОЛЬКО из текста сообщения, ничего не придумывай.

ТЕКСТ:
{message}"""

# Варианты извлекающего промпта: Laya по фичам текста может выбрать вариант; пока —
# дефолт + одна альтернатива «с примером» для текстов без явного тикера.
EXTRACT_PROMPT_VARIANTS = {
    "default": RACE_PROMPT,
    "example": RACE_PROMPT + "\n\nПРИМЕР ответа:\nБумага: Лукойл\nЦена: 8500\n"
               "Потенциал роста: 12\nГоризонт: 3 месяца\nОбоснование: отскок после отчёта",
}

# Порог вероятности noul, ниже которого Laya-решение считается «нет».
_LAYA_THRESHOLD = 0.5

# Типизированные вопросы Laya (один forward-pass на все три).
LAYA_QUESTIONS = {
    "has_bonds": {
        "type": "noul",
        "instructions": "Упоминаются ли в тексте облигации: облигация, ОФЗ, купон, "
                        "доходность к погашению, флоатер, ISIN, ГЗО, корпоративная бумага?",
        "criteria": {"false": "облигаций нет", "true": "облигации упомянуты"},
    },
    "has_stocks": {
        "type": "noul",
        "instructions": "Упоминаются ли в тексте акции или их тикеры/названия эмитентов "
                        "Московской биржи (SBER, Газпром, $ТИКЕР, #ТИКЕР)?",
        "criteria": {"false": "акций нет", "true": "акции упомянуты"},
    },
    "count": {
        "type": "choice",
        "instructions": "Сколько разных ценных бумаг (акций) с сигналами в тексте?",
        "criteria": {"none": "ни одной акции", "one": "ровно одна акция",
                     "several": "несколько акций"},
    },
}

# Ключевые слова для эвристики-фолбэка, когда Laya недоступна.
_BOND_KEYWORDS = ("облиг", "офз", "купон", "доходност", "погашен", "флоатер",
                  "isin", "ru0", "гзо", "корпоративн", "бф ", "а-а ", "нлж")
_STOCK_HINTS = ("акци", "$", "#", "тикер", "таргет", "апсайд", "цель", "растёт",
                "растет", "дивиденд", "лонг", "шорт")
# 🔴 Recall-подстраховка: Laya-multilingual недоопределяет акции (замер: noul=0.045 на
# «Газпром растёт»), а многие сообщения называют эмитента простым словом без $/#/«таргет».
# Карта «часть названия → CANON-ticker»: считаем РАЗНЫЕ эмитенты (одна акция может
# упоминаться и словом, и кодом — это ОДИН эмитент, не два). 2+ разных → multi (defer).
# Лишняя сработка безобидна (гонка скажет «нет»); потерянный сигнал — нет.
_ISSUER_STEMS = {
    "сбер": "SBER", "sber": "SBER",
    "лукойл": "LKOH", "lkoh": "LKOH",
    "газпром": "GAZP", "gazp": "GAZP",
    "норник": "GMKN", "норильск": "GMKN", "gmkn": "GMKN",
    "татнеф": "TATN", "tatn": "TATN",
    "x5": "X5", "икс5": "X5",
    "озон": "OZON", "ozon": "OZON",
    "магнит": "MGNT", "mgnt": "MGNT",
    "северстал": "CHMF", "chmf": "CHMF",
    "фосагр": "PHOR", "фосфор": "PHOR",
    "втб": "VTBR", "vtbr": "VTBR",
    "ростелек": "RTKM", "rtkm": "RTKM",
    "полюс": "PLZL", "plzl": "PLZL",
    "полимет": "PMEK", "pmek": "PMEK",
    "новат": "NVTK", "nvtk": "NVTK",
    "транснеф": "TRNFP", "trnfp": "TRNFP",
    "сургут": "SNGS", "sngs": "SNGS", "сибн": "SIBN", "sibn": "SIBN",
    "аэрофлот": "AFLT", "aflt": "AFLT",
    "совкомфлот": "FLOT", "flot": "FLOT",
    "черкиз": "CHZK", "chzk": "CHZK",
    "мвидео": "MVID", "mvid": "MVID",
    "лср": "LSRG",
}


def _distinct_issuers(low):
    """Мн-во CANON-идентификаторов эмитентов, упомянутых в тексте (по подстроке)."""
    return {iid for stem, iid in _ISSUER_STEMS.items() if stem in low}


# 🔴 Слова из подвалов-хэштегов брокерских рассылок (#мосбиржа #инвестиции #акции
# #аналитика #теханализ) и общие financial-термины. Это НЕ эмитенты, но они попадают
# в [$#]-регулярку и раздувают счётчик «несколько бумаг» → ложный defer → молча
# потерянные сигналы. ЗАМЕР 05.10 (run 20261005_161349): из-за них чистая карточка
# RTKM (msg 2886) уехала в deferred и сгинула. Гасим категории на входе в issuers.
_CATEGORY_WORDS = ("акци", "аналитик", "анализ", "инвестиц", "инвест", "теханализ",
                   "мосбирж", "обзор", "прогноз", "рекомендац", "портфел", "новост",
                   "риски", "драйвер", "дивиденд", "идея", "идеи", "сигнал")


def _canon_issuer_token(tok):
    """Токен из [$#]-регулярки → CANON эмитента по стему _ISSUER_STEMS, иначе верхний
    регистр как есть. Регулярка обрезает токен до 6 знаков (#Сбербанк→'сберба'),
    поэтому сопоставляем префиксы в обе стороны: иначе «$SBER» (латиница) и «#Сбербанк»
    (кириллица) считаются ДВУМЯ разными эмитентами одного Сбера → ложный multi."""
    t = tok.lower()
    for stem, iid in _ISSUER_STEMS.items():
        if t.startswith(stem) or stem.startswith(t):
            return iid
    return tok.upper()


def _is_category_token(tok):
    """Категорийное/подвальный хэштег-слово, а не эмитент. Латинские коды не трогаем
    (это тикеры); кириллицу сверяем с _CATEGORY_WORDS в обе стороны (токен обрезан)."""
    if not re.search(r"[А-Яа-яЁё]", tok):
        return False
    t = tok.lower()
    return any(t.startswith(w) or (len(t) >= 4 and w.startswith(t)) for w in _CATEGORY_WORDS)


def laya_race_enabled():
    """Текстовая ветка laya/race активна (для сообщений без вложений)."""
    return bool(config.LAYA_ENABLED)


def _keyword_decision(text):
    """Эвристика-фолбэк, когда Laya недоступна. presence — по ключевым словам/hints;
    count/multi — по числу РАЗНЫХ эмитентов: объединяем явные тикеры ($X/#Y) и слова
    из _ISSUER_STEMS («Сбер», «Лукойл» …) в CANON-иды, чтобы «$SBER Сбербанк» = 1, а
    «Сбер, Лукойл, Газпром» = 3 → several → defer."""
    low = text.lower()
    bonds = any(k in low for k in _BOND_KEYWORDS)
    stocks = any(k in low for k in _STOCK_HINTS) or bool(re.findall(r"\$[A-Za-zА-Яа-я]{2,6}", text))
    # Собираем эмитентов ОДНИМ каноническим представлением: [$#]-токены прогоняем через
    # _canon_issuer_token (кириллица «#Сбербанк» и латиница «$SBER» сливаются в SBER),
    # категорные хэштеги выбрасываем. Плюс recall по словам без знака (сбер/лукойл…).
    issuers = set()
    for tok in re.findall(r"[$#]([A-Za-zА-Яа-яЁё]{2,6})", text):
        if _is_category_token(tok):
            continue
        issuers.add(_canon_issuer_token(tok))
    issuers |= _distinct_issuers(low)      # recall: эмитент назван простым словом без $/#
    issuers.discard("ОФЗ")                 # индекс/облигации — не «несколько бумаг»
    stocks = stocks or bool(issuers)
    # Страховка от отрицания: «акций тут нет» содержит подстроку «акци» из _STOCK_HINTS,
    # но это ОТСУТСТВИЕ акций. Если названных эмитентов нет и текст явно отрицает акции —
    # не считаем акции присутствующими (иначе bond-only уедет в акционное извлечение).
    if not issuers and re.search(r"акци\w*\s+(?:тут\s+|здесь\s+)?нет|нет\s+акци|без\s+акци", low):
        stocks = False
    count = "several" if len(issuers) >= 2 else ("one" if stocks else "none")
    return {"bonds": bonds, "stocks": stocks, "count": count,
            "multi": count == "several", "source": "keyword",
            "issuers": sorted(issuers), "bonds_p": None, "stocks_p": None}


def decide(text):
    """Decision-слой: есть ли облигации / акции / сколько бумаг.
    Сначала Laya (один forward), при недоступности — keyword-эвристика.
    🔴 Laya-multilingual на финансовом тексте ЗАМЕТНО недоопределяет акции (в smoke
    "Сбербанк SBER" дало has_stocks=0.006). Ложный «нет» здесь опаснее ложного «да»:
    он тихо пропускает сигнал. Поэтому presence берём ОБЪЕДИНЕНИЕМ (Laya ИЛИ keyword),
    а count/defer — за Laya (её сильная сторона — мгновенная классификация).
    -> {'bonds':bool,'stocks':bool,'count':'one|several|none','multi':bool,
        'source':'laya|keyword','bonds_p':float|None,'stocks_p':float|None}"""
    if laya.available():
        try:
            ans = laya.decide(text, LAYA_QUESTIONS)
            bonds_p = float((ans.get("has_bonds") or {}).get("noul") or 0.0)
            stocks_p = float((ans.get("has_stocks") or {}).get("noul") or 0.0)
            count = ((ans.get("count") or {}).get("choice") or "").lower()
            if count not in ("none", "one", "several"):
                count = "one" if stocks_p >= _LAYA_THRESHOLD else "none"
            kw = _keyword_decision(text)          # подстраховка recall по ключевым словам
            bonds = bonds_p >= _LAYA_THRESHOLD or kw["bonds"]
            stocks = stocks_p >= _LAYA_THRESHOLD or kw["stocks"]
            # 🔴 defer (multi) решаем ТОЛЬКО по keyword-подтвеждённым РАЗНЫМ эмитентам.
            # ЗАМЕР 30.09: Laya-multilingual ставит count=several на ОЧЕВИДНО одиночном
            # «Норникель, таргет 15800, потенциал 15%» → доверять её count для defer нельзя:
            # ложный defer ТИХО роняет сигнал (худший из отказов). Пропущенный defer безобиден
            # (обработаем как одиночную бумагу). kw['multi'] = ≥2 разных CANON-эмитента/тикера.
            multi = kw["multi"]
            if multi:
                count = "several"
            elif not stocks:
                count = "none"
            else:
                count = "one"
            return {"bonds": bonds, "stocks": stocks, "count": count, "multi": multi,
                    "source": "laya", "issuers": kw["issuers"],
                    "bonds_p": bonds_p, "stocks_p": stocks_p}
        except laya.LayaUnavailable:
            metrics.inc("laya_decide_fallback")
        except Exception as e:
            metrics.inc("laya_decide_errors")
            print(f"    [laya] decide ошибка: {type(e).__name__}: {e}", flush=True)
    return _keyword_decision(text)


def _num_or_none(tok):
    tok = (tok or "").strip().replace("\u00a0", "").replace(" ", "").replace(",", ".")
    tok = tok.rstrip(".%₽рР ")
    m = re.search(r"-?\d+(?:\.\d+)?", tok)
    if not m:
        return None
    try:
        return float(m.group())
    except ValueError:
        return None


def parse_race_answer(text):
    """Толерантный построчный парсер текстового формата извлекающей ветки.
    -> dict {'signals':[sig], 'bonds':[], 'multi':bool} либо None, если формата нет
    (ни одной распознанной строки-ключа) — значит ответ мусор и гонку надо продолжить.
    Ключи по префиксам: Бумага/Название, Цена/Таргет/Цель, Потенциал/Рост, Горизонт,
    Обоснование/Комментарий. Пустое/«нет» значение => None."""
    if not text or not text.strip():
        return None
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    got = False
    name = price = pct = horizon = rationale = None
    paper_vals = []
    for l in lines:
        low = l.lower()
        val = l.split(":", 1)[1].strip() if ":" in l else ""
        # Префикс «бумаг» ловит и падеж модели («Бумагу:», «Бумаге:»), а не только «Бумага»;
        # \b не ставим — иначе инфлексированная метка не сматчится и сигнал молча теряется.
        if re.match(r"^(бумаг|назван|тикер)", low):
            got = True
            paper_vals.append(val)
            name = val
        elif re.match(r"^(цена|таргет|цель|целевая)\b", low):
            got = True
            price = val
        elif re.match(r"^(потенциал|рост|апсайд|доходность\s*%|\s*%)", low):
            got = True
            pct = val
        elif re.match(r"^(горизонт|срок)\b", low):
            got = True
            horizon = val
        elif re.match(r"^(обоснование|комментарий|вывод|мысль)", low):
            got = True
            rationale = val
    if not got:
        return None
    # Модель может повторять ОДИН и тот же блок «Бумага: X» (болтовня/зацикливание) —
    # дедуп по значению, чтобы повтор НЕ читался как «несколько разных бумаг». Имя —
    # первое НЕЗАГЛУШЕННОЕ (не «нет» и не эхо формата), distinct — число РАЗНЫХ таких имён.
    # 🔴 CoT-ответ = сначала черновик/эхо шаблона, потом финальный заполненный блок
    # (qwen3.6, замер 21.10): раньше бралось ПЕРВОЕ непустое имя, и им оказывалось эхо
    # «Бумага: <название или тикер>» из reasoning — весь ответ бракавался как
    # незаполненный шаблон (race_no_answer), хотя ниже лежал честный блок с ценой.
    _HINT_TOKENS = ("напр", "например", "пояснен", "тикер", "название", "значение",
                    "…", "...", "или ")

    def _race_name_clean(v):
        # Настоящее название акции/тикер не содержит скобок-подсказок и слов-заглушек.
        if any(c in v for c in "<>[]"):
            return False
        lv = v.strip().lower()
        if any(tok in lv for tok in _HINT_TOKENS):
            return False
        # 🔴 обрывок размышления — не название (замер 21.10: у обрезанного по токенам
        # CoT-ответа строка «Бумага: #» — это начало хештега, до которого модель не
        # дописала имя). После снятия пунктуации обязаны остаться буквы/цифры
        # («X5», «T», «Роснефть» — живые тикеры, в том числе однобуквенный T).
        return bool(re.sub(r"[^0-9A-Za-z\u0400-\u04FF]", "", lv))

    named_vals = [v for v in paper_vals if v and v.strip().lower() not in ("", "нет", "-", "—")]
    clean_vals = [v for v in named_vals if _race_name_clean(v)]
    if named_vals and not clean_vals:
        # Все имена — эхо/черновики шаблона: модель не заполнила формат, это не сигнал
        # (None → гонка падает на старый JSON-путь).
        return None
    if clean_vals:
        # Черновики-эхо из reasoning выбрасываем: они не и «несколько», и не имя.
        named_vals = clean_vals
    distinct = {v.strip().lower() for v in named_vals}
    if named_vals:
        name = next(iter([v for v in named_vals if v.strip()])) or name
    name_l = (name or "").lower()
    # «несколько» в строке Бумага или несколько блоков Бумага => отложить (defer)
    multi = len(distinct) >= 2 or "нескольк" in name_l or name_l.strip() == "несколько"
    empty_name = (name_l in ("", "нет", "-", "—", "none", "не указано", "\"\"")
                  or name_l.strip() == "несколько")
    if empty_name:
        # Ни одной реальной бумаги: «несколько» (multi) → чистый defer, «нет» → none.
        return {"signals": [], "bonds": [], "multi": multi}
    short = bool(rationale and "шорт" in rationale.lower())
    target = _num_or_none(price) if price and price.lower() not in ("нет", "-", "—") else None
    target_pct = _num_or_none(pct) if pct and pct.lower() not in ("нет", "-", "—") else None
    hz = (horizon or "").strip()
    if not hz or hz.lower() in ("нет", "-", "—", "не указано", "none"):
        hz = None
    # тикер из строки Бумага: компактный латинно-цифровой код (SBER, X5) — это тикер;
    # иначе ищем вшитый 4-6-буквенный латинский токен, если внутри нет пробела.
    ticker_guess = ""
    nm = (name or "").strip()
    if nm and " " not in nm and re.fullmatch(r"[A-Za-z][A-Za-z0-9]{0,4}", nm):
        ticker_guess = nm.upper()
    else:
        m = re.search(r"[A-Z]{4,6}", nm.upper())
        if m and " " not in nm:
            ticker_guess = m.group()
    sig = {"name": name, "ticker": ticker_guess, "target": target,
           "target_pct": target_pct, "direction": "short" if short else "long",
           "stop": None, "horizon": hz, "dividend": None,
           "quote": (rationale or name or "")[:300]}
    return {"signals": [sig], "bonds": [], "multi": multi}


def _race_call(backend, content):
    """Один удар гонки. backend 'lm' — LM Studio qwen3.6 (CoT-рамблинг, см. AGENTS).
    'omni' — OmniRouter: перебор RACE_OMNI_COMBOS по RACE_OMNI_ATTEMPTS попыток на
    каждый — устойчив к транзитному 503/'Maximum combo retry limit reached' (замер 30.09:
    весь auto/* пул мог лежать; каждый новый удар заново роллит пул провайдеров).
    Пробиваем к первому HTTP-200; остальные комбо — только если предыдущие бросили."""
    if backend == "lm":
        return llm.llm_chat(content, max_tokens=config.RACE_MAX_TOKENS, temperature=0.0,
                            model=config.RACE_MODEL_LM)
    combos = list(getattr(config, "RACE_OMNI_COMBOS", None)) or [config.RACE_MODEL_OMNI]
    if config.RACE_MODEL_OMNI and config.RACE_MODEL_OMNI not in combos:
        combos.insert(0, config.RACE_MODEL_OMNI)
    last_err = None
    # 🔴 НА ПРОБАЦИИ ОДНО КОМБО (замер 13.10): автомат истёк, и первый же удар — проба
    # оживления. omni_chat уже берёт на неё короткий OMNI_PROBE_TIMEOUT и одну попытку,
    # но цикл по RACE_OMNI_COMBOS превращал это снова в 3 × 25с мёртвого ожидания.
    if llm.omni_breaker_state()["fail_streak"] > 0:
        combos = combos[:1]
    for combo in combos:
        try:
            return llm.omni_chat(content, model=combo,
                                 max_tokens=config.RACE_MAX_TOKENS, temperature=0.0,
                                 attempts=config.RACE_OMNI_ATTEMPTS)
        except Exception as e:
            last_err = e
            continue
    raise last_err if last_err else RuntimeError("omni race: нет комбо")


def _single_leg_call(backend, content, omni_skipped):
    """Одна нога — вызывает её напрямую, в этой же нити и БЕЗ бюджета гонки.

    🔴 ЗАЧЕМ (замер 13.10, logs/run_20261013_150150): при открытом автомате омни-нога
    снята, и единственная LM-нога висит в очереди на глобальный `_lm_lock`, который
    держат чужие текстовые фолбэки по 100–190с. `RACE_TIMEOUT=240` считается ОТ СТАРТА
    гонки, то есть INCLUDING ожидание лока, — нога гарантированно не успевала, фиксировался
    `race_no_answer`, и вызывающий шёл на ЗАПАСНОЙ путь (старый JSON-агент), то есть
    ВТОРУЮ такую же очередь в LM: msg=2908 протаймаутился, а запасной агент ждал 474.9с.
    Плюс брошенная нить гонки не разблокируется (`Future.cancel()` не рвёт уже идущий
    HTTP-запрос) и всё равно выстригает лок у того, кто ждал её результата.
    Вызов напрямую: свои потолки у LM уже есть (`LM_TOTAL_BUDGET`, `LM_QUEUE_TIMEOUT`),
    двойная работа не заводится, метрика и события остаются те же."""
    mid = runlog.get_ctx().get("msg_id")
    model = config.RACE_MODEL_LM if backend == "lm" else config.RACE_MODEL_OMNI
    runlog.vprint(f"      [{mid}] гонка: одна нога {backend!r} — вызов напрямую, без "
                  f"бюджета гонки (очередь на _lm_lock в него не входит)")
    try:
        raw = _race_call(backend, content)
    except Exception as e:
        metrics.inc("race_backend_errors")
        runlog.raw(backend, None, None, parsed_ok=False, stage="race",
                   error=f"{type(e).__name__}: {e}")
        runlog.event("race_no_answer", backends=[backend], single_leg=True)
        return None, None
    parsed = parse_race_answer(raw)
    runlog.raw(backend, None, raw, parsed_ok=parsed is not None, stage="race", model=model)
    runlog.event("race_parse", backend=backend, ok=parsed is not None, parsed=parsed,
                 single_leg=True)
    if parsed is None:
        runlog.event("race_no_answer", backends=[backend], single_leg=True)
        return None, None
    metrics.inc("race_win_" + ("lm36" if backend == "lm" else "omni"))
    runlog.event("race_winner", backend=backend, model=model, loser_backends=[],
                 single_leg=True, parsed=parsed)
    if omni_skipped and backend == "lm":
        # 🔴 ОТСУТСТВУЮЩАЯ НОГА = ДЕГРАДАЦИЯ, а не равноценная замена (см. комментарий
        # в конце extract_one): отметку ставит нить воркера, thread-local не перетекает.
        llm.note_local_fallback()
        metrics.inc("race_answered_only_by_local_model")
    return parsed, backend


def extract_one(message_text, prompt=None):
    """Гонка извлечения ОДНОЙ бумаги текстом: параллельно qwen3.6 и Omni, первый
    валидный по формату ответ побеждает, проигравший отменяется.
    -> (extraction_dict|None, backend|None). None — оба бэкенда не дали формата
    (тогда вызывающий падает на старый JSON-путь)."""
    content = (prompt or EXTRACT_PROMPT_VARIANTS["default"]).format(message=message_text) \
        if "{message}" in (prompt or "") else \
        f"СООБЩЕНИЕ:\n{message_text}\n\n{prompt or EXTRACT_PROMPT_VARIANTS['default']}"
    forced = config.RACE_BACKEND
    omni_skipped = False
    if forced in ("lm", "omni"):
        backends = [forced]
    else:
        backends = ["lm", "omni"]
        # omni живёт только если роутер включён и есть ключ — иначе гонка в один бэкенд
        # (форсированный RACE_BACKEND не фильтруем: калибровка/отладка зовёт бэкенд напрямую)
        if "omni" in backends and not (config.TEXT_BACKEND == "omni" and config.OMNI_KEY):
            backends.remove("omni")
        # 🔴 ПРИ ОТКРЫТОМ АВТОМАТЕ ОМНИ-НОГА НЕ НУЖНА ВОВСЕ: omni_chat бросит мгновенно,
        # но нить поднялась бы зря, в журнале было бы «гонка: нити [lm, omni]» (неправда),
        # а метрика race_backend_errors росла бы от заведомо мёртвой ноги.
        if "omni" in backends and llm.omni_dead():
            backends.remove("omni")
            omni_skipped = True
            metrics.inc("race_omni_leg_skipped")
            runlog.vprint(f"      [{runlog.get_ctx().get('msg_id')}] гонка: омни-нога пропущена "
                          f"(автомат открыт, роутер мёртв) — работает только LM")
    if not backends:
        backends = ["lm"]
    metrics.inc("race_runs")
    # 🔴 ОДНА НОГА — ЭТО НЕ ГОНКА: сравнивать не с чем, а бюджет гонки начал бы
    # отсчитывать время, пока нога стоит в очереди за `_lm_lock` (см. `_single_leg_call`).
    if len(backends) == 1:
        return _single_leg_call(backends[0], content, omni_skipped)
    runlog.vprint(f"      [{runlog.get_ctx().get('msg_id')}] гонка: нити {backends}")
    ex = ThreadPoolExecutor(max_workers=len(backends), thread_name_prefix="race")
    futs = {ex.submit(_race_call, b, content): b for b in backends}
    winner = None
    try:
        try:
            for fut in as_completed(futs, timeout=config.RACE_TIMEOUT):
                b = futs[fut]
                try:
                    raw = fut.result()
                except Exception as e:
                    metrics.inc("race_backend_errors")
                    runlog.raw(b, None, None, parsed_ok=False, stage="race",
                               error=f"{type(e).__name__}: {e}")
                    continue
                parsed = parse_race_answer(raw)
                runlog.raw(b, None, raw, parsed_ok=parsed is not None, stage="race",
                           model=(config.RACE_MODEL_LM if b == "lm" else config.RACE_MODEL_OMNI))
                runlog.event("race_parse", backend=b, ok=parsed is not None, parsed=parsed)
                if parsed is not None:
                    metrics.inc("race_win_" + ("lm36" if b == "lm" else "omni"))
                    winner = (parsed, b)
                    runlog.event("race_winner", backend=b,
                                 model=(config.RACE_MODEL_LM if b == "lm" else config.RACE_MODEL_OMNI),
                                 loser_backends=[x for x in backends if x != b],
                                 parsed=parsed)
                    break
        except FuturesTimeout:
            metrics.inc("race_timeout")
            runlog.event("race_timeout", backends=list(backends),
                         timeout_sec=config.RACE_TIMEOUT,
                         note="ни одна нога не дала валидного формата в бюджет")
    finally:
        for f in futs:
            f.cancel()
        ex.shutdown(wait=False, cancel_futures=True)
    if winner is None:
        runlog.event("race_no_answer", backends=list(backends))
    elif omni_skipped and winner[1] == "lm":
        # 🔴 ОТСУТСТВУЮЩАЯ НОГА = ДЕГРАДАЦИЯ, а не равноценная замена: при живом роутере
        # за формат отвечала бы и Omni, а здесь единственный ответ сняла LM-модель, которая
        # на тексте галлюцинирует. Отметка ставится явно, потому что удар был в нити
        # гонки, а решение о коммите — в нити воркера (thread-local не перетекает).
        llm.note_local_fallback()
        metrics.inc("race_answered_only_by_local_model")
    return winner if winner else (None, None)


def _isin_from_name(name, bond_map):
    """Название облигации → ISIN через каталог MOEX (temp/bond_map.json). Пусто, если
    не нашли. Сетевой прогрев каталога делает MOEX-трек; здесь только чтение кэша."""
    try:
        from lib import bond_coupons as bc
        secid = bc.find_secid(name, bond_map)
        if secid:
            return (bond_map.get(secid) or {}).get("isin") or ""
    except Exception:
        pass
    return ""


def extract_bonds(message_text):
    """Bond-ветка: ISIN по regex из текста + названия быстрым вызовом модели, для
    названия без ISIN — поиск по каталогу MOEX. -> [{'name','isin','coupon_note'}]."""
    bonds, seen = [], set()
    up = message_text.upper()
    for isin in dict.fromkeys(re.findall(r"\bRU\d{2}[A-Z0-9]{8}\b", up)):
        seen.add(isin)
        bonds.append({"name": "", "isin": isin, "coupon_note": ""})
    # 🔴 Названия облигаций — ТЕКСТ, значит Omni (`text_chat`), а НЕ LM. Раньше сидело
    # на `llm_chat` (LM, qwen3.6): текстовые bond-вызовы interleaved с фото занимали
    # `_lm_lock` и прилетали в момент, когда LM как раз перегружала 35B-модель после
    # вижен-payload → vision-attach падали (замер 05.10, run 20261005). Теперь LM —
    # строго под зрение; Omni лёг → `text_chat` сам упадёт на LM (штатный фолбэк).
    bmodel = config.OMNI_MODEL if (config.TEXT_BACKEND == "omni" and config.OMNI_KEY) else config.MODEL_PRIMARY
    try:
        # 🔴 НАСТЕННЫЙ БЮДЖЕТ (замер 13.10, logs/run_20261013_162933): при мёртвом роутере
        # этот удар падал на LM Studio и брал там весь LM_TOTAL_BUDGET=900с на список
        # названий, то есть облигации вставали в глобальный `_lm_lock` перед фото.
        # 🔴 RACE_MAX_TOKENS → BONDS_MAX_TOKENS (замер 13.10, run_20261013_180424):
        # 350 токенов — это для гонки (одна бумага), а бонды могут вернуть несколько
        # строк. При disabled thinking 500 токенов хватает на 4–5 облигаций.
        raw = llm.text_chat(BONDS_PROMPT.format(message=message_text),
                            max_tokens=config.BONDS_MAX_TOKENS, temperature=0.0,
                            budget_sec=(config.BONDS_BUDGET_SEC
                                        if config.BONDS_BUDGET_SEC else None))
        runlog.raw("text", None, raw, parsed_ok=True, stage="bonds", model=bmodel)
    except Exception as e:
        metrics.inc("bond_extract_errors")
        if "бюджет" in str(e):
            # «бэкенд молчит» и «время фазы вышло» — РАЗНЫЕ причины, и лечатся по-разному
            metrics.inc("bond_budget_aborts")
            runlog.event("bonds_budget", budget_sec=config.BONDS_BUDGET_SEC,
                         n_isin_regex=len(bonds), error=str(e))
        print(f"    [bonds] быстрый вызов не удался: {type(e).__name__}: {e}", flush=True)
        runlog.event("bonds_error", error=f"{type(e).__name__}: {e}",
                     n_isin_regex=len(bonds))
        return bonds
    bond_map = {}
    names_cache_needed = bool(re.search(r"облигаци|офз|купон", up, re.IGNORECASE))
    # 🔴 ПАРСЕР (замер 14.10, temp/probe_bond_tokens.py): на LM Studio qwen3.6 никогда
    # не доходит до чистого content — text_chat получает reasoning_content (`content or
    # think` в llm._lm_request), где модель ЭХО-ЦИТИРУЕТ строку формата из промпта и
    # черновики. Поэтому: ищем паттерн где угодно в строке (re.search, не startswith —
    # LM добавляет markdown/жирный/маркеры), НО отбрасываем эхо шаблона: настоящее
    # название облигации никогда не содержит угловых скобок '<'/'>' или многоточия '…',
    # а строка формата «Облигация: <название> | ISIN: <RU000...» содержит. Без этого
    # фильтра парсер выдаёт фантомные бонды из самого промпта.
    _BOND_LINE_RE = re.compile(r"облигация\s*:\s*(.+)", re.IGNORECASE)
    for line in raw.splitlines():
        m = _BOND_LINE_RE.search(line)
        if not m:
            continue
        val = m.group(1).strip()
        # Убираем markdown / жирный / обратные кавычки
        val = re.sub(r"[*_`#]+", "", val).strip()
        # Эхо строки формата/плейсхолдеров — не настоящий бонд
        if "<" in val or ">" in val or "…" in val:
            continue
        parts = [p.strip() for p in val.split("|")]
        nm = parts[0] if parts else ""
        # 🔴 Отрицание модель приукрашивает: «"нет"», «нет✅», «нет". I will just
        # output…», «нет (exactly as requested)». Точное сравнение nm=='нет' такие
        # хвосты пропускает → фантомный бонд с именем «нет…». Реальное название так
        # не выглядит: чистим от знаков/эмодзи и берём ПЕРВОЕ слово — если это
        # отрицание, строка не бонд. («ОФЗ-ПД» → голова «офз-пд», не трогается.)
        nm_head = re.sub(r"[^0-9A-Za-z\u0400-\u04FF\-—]+", " ", nm).strip().lower().split(" ", 1)[0]
        if nm_head in ("нет", "none", "no", "-", "—", ""):
            continue
        isin = ""
        for p in parts[1:]:
            m = re.search(r"RU\d{2}[A-Z0-9]{8}", p.upper())
            if m:
                isin = m.group()
                break
        note = ""
        for p in parts:
            if p.lower().startswith("купон:"):
                note = p.split(":", 1)[1].strip()
                # На LM Studio ответ живёт в reasoning, и после «Купон: нет» на той же
                # строке тянется хвост размышления («нет since ОФЗ-ПД is a type…»). Если
                # первый токен — отрицание, купона нет: схлопываем заметку в пусто.
                first = note.lower().split(" ", 1)[0].strip(".!,;")
                if first in ("нет", "none", "-", "—", "no"):
                    note = ""
        if not isin and nm:
            if not bond_map and names_cache_needed:
                try:
                    from lib import bond_coupons as bc
                    bond_map = bc.load_bond_map()
                except Exception:
                    bond_map = {}
            isin = _isin_from_name(nm, bond_map)
        key = isin or nm.lower()
        if key in seen:
            continue
        seen.add(key)
        bonds.append({"name": nm, "isin": isin, "coupon_note": note})
    runlog.event("bonds_extracted", n_bonds=len(bonds), bonds=bonds)
    return bonds


def select_prompt_variant(text, decision):
    """Выбор варианта извлекающего промпта. 🔴 ЗАМЕР 30.09 (temp/prompt_lab.py): вариант
    «example» с заполненным образцом заставляет qwen3.6 КОПИРОВАТЬ значения примера в
    чужое сообщение (в текст про Сбербанк модель выдала «Бумага: Лукойл, Цена 8500» —
    фиктивный сигнал). Поэтому всегда берём «default» (без конкретного образца).
    Точный роутинг через Laya-choice — следующий шаг, когда будет живой надёжный бэкенд.
    Но когда быстрый decision-слой уверенно распознал РОВНО ОДНОГО эмитента (канон-тикер
    из $/# или _ISSUER_STEMS), его ИМЯ — надёжный сигнал: подкрепляем промпт этим тикером,
    чтобы мелкая генеративная нога не галлюцинировала название и не ветвила один сигнал в
    «несколько». Числа (цена/%/горизонт) по-прежнему ТОЛЬКО из текста."""
    prompt = EXTRACT_PROMPT_VARIANTS["default"]
    if decision and decision.get("count") == "one":
        iss = decision.get("issuers") or []
        if len(iss) == 1 and iss[0]:
            prompt += ("\n\nУточнение классификатора: в этом сообщении РОВНО ОДНА бумага, "
                       "эмитент — {0}. Впиши это название/тикер в строку «Бумага»; числа "
                       "(цена, проценты, горизонт) бери только из текста сообщения."
                       ).format(iss[0])
    return prompt


def _signal_from_name(name):
    """Минимальный сигнал по подтверждённому классификатором канон-тикеру/имени (без
    цен—только идентичность бумаги). Нужен, чтобы болтовня/пустой ответ слабой генеративной
    ноги НЕ ронял классификаторно-подтверждённый одиночный сигнал."""
    return {"name": name, "ticker": name, "target": None, "target_pct": None,
            "direction": "long", "stop": None, "horizon": None, "dividend": None,
            "quote": ""}


def _record_laya(outcome, decision, result):
    """Единая запись исхода текстовой ветки в журнал (laya_extract). Зовётся и
    laya_extract, и split_and_extract — чтобы blame видел одиночный путь и верхний
    уровень дробления одними и теми же событиями."""
    rec = {"outcome": outcome, "branch": "laya_race", "decision": decision}
    if isinstance(result, dict):
        rec["n_signals"] = len(result.get("signals") or [])
        rec["n_bonds"] = len(result.get("bonds") or [])
        rec["backend"] = result.get("backend")
        rec["signals"] = result.get("signals")
        rec["bonds"] = result.get("bonds")
    elif outcome.startswith("deferred"):
        rec["defer_reason"] = ("decision-слой: несколько разных бумаг" if outcome == "deferred"
                               else "гонка сказала «несколько», классификатор не подтвердил сингл")
    elif outcome == "fallback_json":
        rec["defer_reason"] = "гонка не дала формата, классификатор не назвал бумагу -> старый JSON-агент"
    runlog.event("laya_extract", **rec)


def laya_extract(message_text):
    """Текстовая ветка: Laya-решение → bond-ветка + гонка-извлечение одной акции.
    -> 'deferred' (несколько бумаг) | None (laya/race не справились, нужен старый
    JSON-путь) | {'signals':[...], 'bonds':[...]} (успех, можно на судью/коммит).

    Обёртка нужна одной целью: ЗАПИСАТЬ исход на КАЖДОМ выходе, включая ранние
    (laya недоступна, defer, только облигации, шум-гейт, ремонт сингла, фолбэк).
    Без этого «что работает, а что нет» пришлось бы восстанавливать по метрикам.
    Дробление многобумажных сообщений — в split_and_extract (он зовёт этот же inner)."""
    outcome, decision, result = _laya_extract_inner(message_text)
    _record_laya(outcome, decision, result)
    return result


def _laya_extract_inner(message_text):
    """Ядро текстовой ветки. Возвращает (outcome, decision|None, result)."""
    if not laya.available():
        # plan §5: Laya недоступна/таймаут → НЕ гоняем keyword+race, а сразу на старый
        # полный JSON-агент (метрикy laya_unavailable_fallback ставит laya.available()).
        return "no_laya", None, None
    decision = decide(message_text)
    metrics.inc("laya_decide_" + decision["source"])
    if decision["multi"]:
        return "deferred", decision, "deferred"
    bonds = extract_bonds(message_text) if decision["bonds"] else []
    if not decision["stocks"]:
        # облигации есть или ничего — акций не извлекаем
        return ("bonds_only" if bonds else "empty"), decision, \
            {"signals": [], "bonds": bonds, "multi": False}
    # Не гоняем генеративную ногу на безымянном тексте. Если decision-слой НЕ распознал
    # ни одного эмитента/тикера (keyword-канал пуст), а «stocks» дала только Laya — на шуме
    # («скучный рынок, никаких идей») слабая модель породит галлюцинацию названия вместо
    # «нет». Без именованной бумаги извлекать нечего → считаем отсутствие сигнала.
    if not decision.get("issuers"):
        return "noise_gate", decision, {"signals": [], "bonds": bonds, "multi": False}
    prompt = select_prompt_variant(message_text, decision)
    extraction, backend = extract_one(message_text, prompt=prompt)
    # Классификатор подтвердил РОВНО ОДНУ бумагу — он и есть арбитр идентичности; болтовня
    # слабой генеративной ноги (несколько блоков / «несколько» / кириллический тикер / пустой
    # ответ) НЕ должна ронять валидный одиночный сигнал в defer/None.
    iss = decision.get("issuers") or []
    known = iss[0] if (decision.get("count") == "one" and len(iss) == 1) else None
    outcome = "ok"
    if extraction is None:
        if known:
            metrics.inc("laya_race_repair_single")
            extraction = {"signals": [_signal_from_name(known)], "bonds": [], "multi": False}
            outcome = "ok_repair_single"
        else:
            metrics.inc("laya_race_fallback")
            return "fallback_json", decision, None
    elif extraction.get("multi"):
        # Единственный арбитр defer — decision-слой (он выше вернул 'deferred' для
        # keyword-подтверждённого «несколько»). «Multi» от генеративной ноги на
        # классификаторно ОДИНОЧНОМ сообщении — фантом модели, а НЕ реальный defer.
        if extraction.get("signals"):
            extraction = dict(extraction)
            extraction["multi"] = False
            outcome = "ok_phantom_multi_dropped"
        elif known:
            metrics.inc("laya_race_repair_single")
            extraction = {"signals": [_signal_from_name(known)], "bonds": [], "multi": False}
            outcome = "ok_repair_single"
        else:
            return "deferred_race_multi", decision, "deferred"
    # Канон-тикер подтверждённого эмитента поверх искажённого («МГНТ») или пустого.
    if known and extraction.get("signals"):
        s0 = extraction["signals"][0]
        if (s0.get("ticker") or "").upper() != known:
            s0["ticker"] = known
            outcome = "ok_ticker_canonized" if outcome == "ok" else outcome
    extraction["bonds"] = bonds
    extraction["backend"] = backend
    return outcome, decision, extraction


# ---------------------------------------------------------------- РАЗБИЕНИЕ МНОГОБУМАЖНЫХ СООБЩЕНИЙ
# Узкая текстовая ветка (_laya_extract_inner) берёт ОДНУ бумагу: «несколько» → defer.
# Раньше defer парковал ВСЁ сообщение и оно терялось целиком. Здесь дробим его на куски,
# каждый из которых снова проходит decide: сначала абзацы (пустая строка), затем
# строки/предложения внутри абзаца. Делимый кусок едет по точному однократному пути;
# неразделимый атом (одна фраза про 2+ бумаги: «Сбер и Лукойл — 300 и 8500
# соответственно») остаётся припаркованным с составным id {msg_id}:{абзац}:{строка}.
# На старый JSON-агент атомы НЕ уводим — решение владельца: такие фразы редки, мороки с
# ними больше, чем толку.
_SPLIT_MAX_SEGMENTS = 40          # потолок кусков: защита от «дайджеста» на сотни вызовов


def _is_defer(outcome):
    return outcome in ("deferred", "deferred_race_multi")


def _split_paragraphs(text):
    """Абзацы — по пустой строке. Одиночный перевод строки НЕ граница абзаца (иначе
    «Сбер\nтаргет 300» разъехалось бы): на строки абзац дробим вторым уровнем и только
    когда он сам по себе всё ещё multi."""
    return [p.strip() for p in re.split(r"\n[ \t]*\n", text) if p.strip()]


def _split_lines(text):
    """Строки/предложения внутри абзаца: режем по переводу строки и по [.!?…]+пробел,
    НЕ трогая точки/запятые внутри чисел (8 500.50, 12,5, дата 12.09) — иначе парсер
    разрежет цену пополам. Защита: цифры-разделитель-цифра временно подменяем \x01/\x02."""
    guarded = re.sub(r"(?<=\d)\.(?=\d)", "\x01", text)
    guarded = re.sub(r"(?<=\d),(?=\d)", "\x02", guarded)
    parts = re.split(r"\n|(?<=[.!?…])\s+", guarded)
    out = []
    for p in parts:
        p = p.replace("\x01", ".").replace("\x02", ",").strip()
        if p:
            out.append(p)
    return out


def split_and_extract(message_text):
    """Текстовая ветка с дроблением многобумажных сообщений.

    -> список сегментов {'seg', 'text', 'result', 'outcome'}:
      • result — dict (на судью/коммит), None (нужен старый JSON-агент на этот кусок)
        или строка 'deferred' (атом не разделился — вызывающий паркует по составному id);
      • seg — None, если всё сообщение прошло одним куском (одиночная бумага: путь ровно
        как раньше, ноль регресса), иначе кортеж (№абзаца, №строки) для id парковки.
    laya_extract сохранён без изменений (его зовут тесты); добавлен лишь каскад дробления,
    который запускается ТОЛЬКО когда весь текст дал defer."""
    outcome, decision, result = _laya_extract_inner(message_text)
    _record_laya(outcome, decision, result)
    if not _is_defer(outcome):
        return [{"seg": None, "text": message_text, "result": result, "outcome": outcome}]

    metrics.inc("split_attempted")
    paras = _split_paragraphs(message_text)
    if len(paras) > _SPLIT_MAX_SEGMENTS:
        metrics.inc("split_too_many")
        runlog.event("split", decision="parked_whole", n_paragraphs=len(paras))
        return [{"seg": None, "text": message_text, "result": "deferred", "outcome": outcome}]

    segments = []
    for p, para in enumerate(paras):
        if len(segments) >= _SPLIT_MAX_SEGMENTS:
            segments.append({"seg": (p, 0), "text": para, "result": "deferred",
                             "outcome": "split_overflow"})
            metrics.inc("split_too_many")
            break
        o1, _d1, r1 = _laya_extract_inner(para)
        if not _is_defer(o1):
            segments.append({"seg": (p, None), "text": para, "result": r1, "outcome": o1})
            continue
        sents = _split_lines(para)
        if len(sents) <= 1:
            # абзац = одна строка и она multi → не делим, паркуем атом
            segments.append({"seg": (p, 0), "text": para, "result": "deferred", "outcome": o1})
            continue
        for l, sent in enumerate(sents):
            o2, _d2, r2 = _laya_extract_inner(sent)
            segments.append({"seg": (p, l), "text": sent,
                             "result": ("deferred" if _is_defer(o2) else r2), "outcome": o2})

    n_park = sum(1 for s in segments if s["result"] == "deferred")
    n_ok = sum(1 for s in segments if isinstance(s["result"], dict)
               and (s["result"].get("signals") or s["result"].get("bonds")))
    metrics.inc("split_segments", len(segments))
    metrics.inc("split_parked", n_park)
    metrics.inc("split_resolved", n_ok)
    runlog.event("split", n_segments=len(segments), n_resolved=n_ok, n_parked=n_park,
                 outcomes=[s["outcome"] for s in segments])
    return segments
