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
агент заново, если он уже дал валидный JSON (хеш текста — защита от протухания)."""
import hashlib
import json
import os
import re

from . import config, llm, metrics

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
- Если указана только доходность/потенциал в % — клади в target_pct, а target = null.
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


def _backend_sig():
    """Подпись текстового бэкенда для кэша: сменили модель/бэкенд — старые ответы
    не переиспользуются, иначе новый анализатор нельзя ни протестировать, ни прогреть.
    Скобок/слешей в имени быть не должно: id вида 'auto/tools' без санитайзера
    превращался в путь temp/agent_raw/..._omni_auto/tools_*.json (несуществующая папка)."""
    sig = f"omni:{config.OMNI_MODEL}" if _is_omni() else f"lm:{config.MODEL_PRIMARY}"
    return re.sub(r"[^0-9A-Za-z._-]", "_", sig)


def _judge_sig():
    """Подпись судьи — отдельная: у него своя модель и свой режим размышления.
    Без неё вердикты, снятые с другим флагом thinking, притворялись бы свежими
    и переживали перезапуск с новым судьёй."""
    model = (config.OMNI_JUDGE_MODEL or config.OMNI_MODEL) if _is_omni() else config.MODEL_PRIMARY
    think = "nothink" if config.JUDGE_DISABLE_THINKING else "think"
    return f"{_backend_sig()}_judge-{re.sub(r'[^0-9A-Za-z._-]', '_', model)}_{think}"


def _raw_cache_path(msg_id, message_text, attachment_text):
    # в хеш входит промпт: поменяли формулировку — старый ответ не должен делать вид, что он свежий
    h = hashlib.sha1((EXTRACT_PROMPT + "\n" + _backend_sig() + "\n" + message_text + "\n"
                      + attachment_text).encode("utf-8")).hexdigest()[:12]
    return os.path.join(config.AGENT_RAW_DIR, f"{msg_id}_{_backend_sig()}_{h}.json")


def extract_signals(msg_id, message_text, attachment_text=""):
    """Агент-извлекатель с кэшем. Возвращает {'signals': [...], 'bonds': [...]}."""
    cache = _raw_cache_path(msg_id, message_text, attachment_text)
    if os.path.exists(cache):
        try:
            with open(cache, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data.get("signals"), list) and isinstance(data.get("bonds"), list):
                metrics.inc("agent_raw_cache_hits")
                return data
        except Exception:
            pass

    content = (
        f"ТЕКСТ СООБЩЕНИЯ:\n{message_text}\n\n"
        f"РАСПОЗНАННЫЙ ТЕКСТ ВЛОЖЕНИЯ (фото/PDF):\n{attachment_text or '(нет вложения)'}\n\n"
        f"{EXTRACT_PROMPT}"
    )
    last_err = None
    with metrics.span("agent_extract"):
        for _ in range(config.MAX_LM_ATTEMPTS):
            try:
                raw = llm.text_chat(content, max_tokens=2000)
                data = llm.extract_json(raw)
                if not isinstance(data.get("signals"), list) or not isinstance(data.get("bonds"), list):
                    raise ValueError("схема JSON неполная")
                _write_json(cache, data)      # кэш — не причина терять хороший ответ
                return data
            except Exception as e:
                last_err = e
    raise RuntimeError(f"агент не дал валидный JSON за {config.MAX_LM_ATTEMPTS} попыток: {last_err}")


def _judge_cache_path(message_text, attachment_text, extraction):
    h = hashlib.sha1((JUDGE_PROMPT + "\n" + _judge_sig() + "\n" + message_text + "\n"
                      + attachment_text + "\n"
                      + json.dumps(extraction, ensure_ascii=False, sort_keys=True)
                      ).encode("utf-8")).hexdigest()[:12]
    return os.path.join(config.AGENT_RAW_DIR, f"judge_{_judge_sig()}_{h}.json")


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
    Свой список problems печатает stages (там разбор построчно)."""
    if extraction is final or extraction == final:
        return
    for line in _diff_extraction(extraction, final) or ["правок нет: итог судьи совпадает с ответом агента"]:
        print(f"    [судья] {line}", flush=True)


def judge_extraction(message_text, attachment_text, extraction):
    """Судья — последняя инстанция. Возвращает (verified: bool, final_extraction: dict,
    problems: list). final_extraction — ответ агента, если судья не нашёл ни одной
    правки, и corrected судьи, если нашёл (проверка размышлением, не по формальному
    verified)."""
    cache = _judge_cache_path(message_text, attachment_text, extraction)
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
                _report_judge(data.get("agent") or extraction, data["extraction"])
                return verified, data["extraction"], problems
        except Exception:
            pass

    content = JUDGE_PROMPT.format(
        message=message_text,
        attachment=(attachment_text or "(нет)"),
        extraction=json.dumps(extraction, ensure_ascii=False),
    )
    last_err = None
    with metrics.span("judge"):
        for _ in range(config.JUDGE_MAX_ATTEMPTS):
            try:
                # судья — дешёвый быстрый режим по умолчанию (auto/tools, thinking выключен):
                # он проверяет формат и числа, а не рассуждает. Флаг и модель — из config,
                # меняются в .env без правки кода
                raw = llm.text_chat(content, max_tokens=config.JUDGE_MAX_TOKENS,
                                    model=config.OMNI_JUDGE_MODEL or None,
                                    disable_thinking=config.JUDGE_DISABLE_THINKING)
                data = llm.extract_json(raw)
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
                    _write_cache(cache, verified, extraction, problems, agent_out=extraction)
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
                    _write_cache(cache, verified, extraction, problems, agent_out=extraction)
                    return verified, extraction, problems
                metrics.inc("judge_corrections_applied")
                if verified:
                    metrics.inc("judge_verified_but_corrected")
                _report_judge(extraction, merged)
                # данные — итог судьи, поэтому проверено: верно; его problems видны рядом
                _write_cache(cache, True, merged, problems, agent_out=extraction)
                return True, merged, problems
            except Exception as e:
                last_err = e
    # судья не смог дать валидный ответ — не блокируем пайплайн, фиксируем как непроверенный
    metrics.inc("judge_failures")
    print(f"    [судья] исчерпал {config.JUDGE_MAX_ATTEMPTS} попыток ({last_err}), "
          f"помечаю verified=false", flush=True)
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
