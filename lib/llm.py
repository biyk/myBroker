"""Низкий уровень работы с LLM-бэкендами.

Два сервера, у каждого своя роль:
  * LM Studio  (`llm_chat`)  — зрение (картинки и PDF без текстового слоя)
                             И фолбэк текста, если OmniRouter лёг;
  * OmniRouter (`omni_chat`) — текст: агент-извлекатель и судья (быстрее и не греет GPU);
  * `text_chat` — диспетчер: отдаёт текст на OmniRouter (OMNI_MODEL, attempts ударов),
    а если роутер лёг — молча падает на LM Studio, чтобы прогон не вставал.
🔴 ОДНА МОДЕЛЬ на каждом бэкенде. Ни LM-фолбэка по MODEL_FALLBACK, ни Omni-
цепочки с OMNI_MODEL_ALT: LM при свопе моделей грузит другой .gguf с диска
(винт кряхтит), а `auto/best-reasoning` хуже на тексте и ест таймауты.
Ретраи идут в ту же модель с паузами (сервер может быть «холодным»)."""
import json
import re
import threading
import time

import requests

from . import config, metrics

# LM Studio и параллельные запросы к нему = риск краша сервера на большом вижен-
# payload. В 2-потоковом прогоне зрение обязано идти строго по очереди.
# 🔴 ОЧЕРЕДЬ НА ЛЮБОЙ ЗАПРОС К LM: через этот же лок идут и вижен, и текстовый
# фолбэк (llm_chat вызывается из text_chat при падении OmniRouter). Одна нить
# внутри LM в любой момент времени — свопов моделей и HTTP 500 от конкуренции нет.
_lm_lock = threading.Lock()
_lm_lock_holder = threading.local()  # для отладки: кто держит лок

# Хуки вокруг блокирующего ожидания _lm_lock: воркер-нить освобождает слот
# активного агента пока ждёт LM и забирает обратно после. Ставит stages.
_before_lm_wait = None
_after_lm_wait = None


def set_lm_wait_hooks(before, after):
    """before() вызывается перед блокирующим _lm_lock.acquire(), after() — после
    освобождения лока. Нужны, чтобы waiting на LM не съедал слот MAX_AGENTS.
    При try-lock успехе (LM свободен) хуки НЕ дёргаются — fast-path без churn."""
    global _before_lm_wait, _after_lm_wait
    _before_lm_wait = before
    _after_lm_wait = after


def _choice_message(data):
    msg = (data.get("choices") or [{}])[0].get("message", {})
    return msg.get("content") or msg.get("reasoning_content") or ""


def llm_chat(content, max_tokens=2000, temperature=0.1, model=None):
    """POST /v1/chat/completions на LM Studio. По умолчанию ОДНА модель
    (MODEL_PRIMARY — вижен). `model` — явный id для текстовой ноги гонки
    (RACE_MODEL_LM, напр. non-CoT phi-3): зрение не трогает, сериализация та же.
    content — str или list (мультимодально: текст + image_url).
    Вызовы сериализуются глобальным локом: параллельного удара по LM нет.
    Если лок занят — освобождаем слот активного агента (хук `before`), ждём,
    забираем слот обратно (хук `after`).n    Fast path: лок свободен — работаем не отпуская слот активного агента."""
    t0 = time.perf_counter()
    thread_name = threading.current_thread().name
    # Fast path: лок свободен — работаем не отпуская слот активного агента.
    if _lm_lock.acquire(blocking=False):
        _lm_lock_holder.thread = thread_name
        _lm_lock_holder.t0 = t0
        try:
            return _llm_chat_locked(content, max_tokens=max_tokens, temperature=temperature, model=model)
        finally:
            dt = time.perf_counter() - t0
            print(f"      [llm] ← {thread_name} освободил лок (держал {dt:.1f}с)", flush=True)
            _lm_lock.release()
    # Slow path: LM занята — отдаём рабочий слот, встаём в очередь.
    print(f"      [llm] {thread_name} ждёт _lm_lock (занят {_lm_lock_holder.thread if hasattr(_lm_lock_holder, 'thread') else '?'}) ...", flush=True)
    if _before_lm_wait is not None:
        _before_lm_wait()
    try:
        t_wait = time.perf_counter()
        with _lm_lock:
            dt_wait = time.perf_counter() - t_wait
            print(f"      [llm] {thread_name} получил лок после ожидания {dt_wait:.1f}с", flush=True)
            _lm_lock_holder.thread = thread_name
            _lm_lock_holder.t0 = time.perf_counter()
            return _llm_chat_locked(content, max_tokens=max_tokens, temperature=temperature, model=model)
    finally:
        if _after_lm_wait is not None:
            _after_lm_wait()


def _lm_pause(last_err, attempt):
    """Пауза перед повторным ударом в LM. Растёт с номером попытки; на ошибках вида
    «сервер грузит модель» (load/abort/startup/terminated/500) берёт более длинный
    LM_RELOAD_PAUSE: тяжёлую 35B LM Studio поднимает с диска 20–40 с, короткая пауза
    возвращает запрос в полуготовый сервер и попытка сгорает впустую."""
    reloadish = bool(re.search(
        r"load|abort|startup|terminated|internal server|protocol|connection|50[0234]",
        (last_err or ""), re.I))
    step = config.LM_RELOAD_PAUSE if reloadish else config.LM_RETRY_PAUSE
    return min(step * (attempt + 1), 90)


def _llm_chat_locked(content, max_tokens, temperature, model=None):
    last_err = None
    metrics.inc("lm_calls_attempted")
    total = max(1, config.LM_ATTEMPTS)
    thread_name = threading.current_thread().name
    # Одна модель, N попыток с растущей паузой (LM Studio перегружает модель после
    # большого vision-payload — ранний ретрай приходит в тот же 500).
    for attempt in range(total):
        model = model or config.MODEL_PRIMARY
        payload = {
            "model": model,
            "messages": [{"role": "user", "content": content}],
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        t_req = time.perf_counter()
        print(f"      [llm] → {thread_name} попытка {attempt+1}/{total} ({model}) ...", flush=True)
        try:
            r = requests.post(config.LM_URL, json=payload,
                              timeout=(config.LM_CONNECT_TIMEOUT, config.LM_READ_TIMEOUT))
            dt = time.perf_counter() - t_req
            if r.status_code != 200:
                # тело ответа говорит полезнее кода: ООМ/перезагрузка модели/битый payload
                err_msg = f"HTTP {r.status_code}: {r.text[:300]}"
                print(f"      [llm] ✗ {thread_name} попытка {attempt+1} за {dt:.1f}с: {err_msg}", flush=True)
                raise RuntimeError(err_msg)
            out = _choice_message(r.json())
            if out.strip():
                metrics.inc("lm_calls_ok")
                print(f"      [llm] ✓ {thread_name} попытка {attempt+1} за {dt:.1f}с: {len(out)} зн.", flush=True)
                return out
            last_err = "empty response"
            print(f"      [llm] ✗ {thread_name} попытка {attempt+1} за {dt:.1f}с: пустой ответ", flush=True)
        except Exception as e:
            dt = time.perf_counter() - t_req
            last_err = f"{type(e).__name__}: {e}"
            print(f"      [llm] ✗ {thread_name} попытка {attempt+1} за {dt:.1f}с: {last_err}", flush=True)
        metrics.inc("lm_errors")
        # после большого вижен-payload LM Studio часто перезагружает модель: секунды,
        # а не доли — без паузы все попытки приходят в один и тот же 500. После
        # последней попытки не спим — сразу выходим из цикла и поднимаем исключение.
        if attempt + 1 < total:
            pause = _lm_pause(last_err, attempt)
            print(f"      [llm] {thread_name} пауза {pause:.0f}с перед попыткой {attempt+2}", flush=True)
            time.sleep(pause)
    raise RuntimeError(f"LM Studio недоступен: {last_err}")


def omni_chat(content, model=None, max_tokens=2000, temperature=0.1, attempts=None,
              disable_thinking=None):
    """POST /chat/completions на OmniRouter. content — str (текстовые задачи).
    🔴 ОДНА МОДЕЛЬ (OMNI_MODEL), попыток `attempts`, пауза между ними растёт:
    холодный роутер может думать минуту-две. После исчерпания попыток — raise,
    а `text_chat` перехватит и упадёт на LM Studio. OMNI_MODEL_ALT (
    `auto/best-reasoning`) убрана из цепочки: хуже на тексте, ест таймауты."""
    if not config.OMNI_KEY:
        raise RuntimeError("OMNI_KEY не задан (см. .env)")
    primary = model or config.OMNI_MODEL
    total = attempts or max(3, config.MAX_LM_ATTEMPTS)
    if disable_thinking is None:
        disable_thinking = config.OMNI_DISABLE_THINKING
    url = config.OMNI_BASE.rstrip("/") + "/chat/completions"
    headers = {"Authorization": f"Bearer {config.OMNI_KEY}", "Content-Type": "application/json"}
    last_err = None
    metrics.inc("omni_calls_attempted")
    for i in range(total):
        use_model = primary
        payload = {
            "model": use_model,
            "messages": [{"role": "user", "content": content}],
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        # reasoning-моделям thinking нужен, остальным — тормозит и пачкает ответ
        if disable_thinking and "reasoning" not in use_model:
            payload["thinking"] = {"type": "disabled"}
        t0 = time.perf_counter()
        try:
            r = requests.post(url, headers=headers, json=payload,
                              timeout=(config.OMNI_CONNECT_TIMEOUT, config.OMNI_READ_TIMEOUT))
            if r.status_code != 200:
                # тело ответа роутера и есть настоящая причина (503/квота/нет апстрима)
                raise RuntimeError(f"HTTP {r.status_code}: {r.text[:500]}")
            data = r.json()
            out = _choice_message(data)
            dt = time.perf_counter() - t0
            if out.strip():
                metrics.inc("omni_calls_ok")
                metrics.inc("omni_seconds", round(dt))
                metrics.inc("omni_cold_calls", 1 if dt > 60 else 0)
                usage = data.get("usage") or {}
                metrics.inc("omni_prompt_tokens", usage.get("prompt_tokens") or 0)
                metrics.inc("omni_completion_tokens", usage.get("completion_tokens") or 0)
                return out
            last_err = "empty response"
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"
        metrics.inc("omni_errors")
        if i + 1 < total:
            time.sleep(min(3 * (i + 1), 20))
    raise RuntimeError(f"OmniRouter недоступен: {last_err}")


def text_chat(content, max_tokens=2000, temperature=0.1, model=None, attempts=2,
              disable_thinking=None):
    """Текстовая задача (агент/судья): сначала OmniRouter, при отказе — LM Studio.
    attempts — число попыток внутри роутера; валидность JSON перепроверяет вызывающий код.
    disable_thinking=None — как решит config.OMNI_DISABLE_THINKING; для судьи свой флаг config.JUDGE_DISABLE_THINKING (по умолчанию 1: быстрый режим, thinking отключён). У LM Studio отдельного переключателя нет."""
    if config.TEXT_BACKEND == "omni" and config.OMNI_KEY:
        try:
            return omni_chat(content, model=model, max_tokens=max_tokens,
                             temperature=temperature, attempts=attempts,
                             disable_thinking=disable_thinking)
        except Exception as e:
            metrics.inc("omni_fallback_to_lm")
            print(f"[omni] текст не прошёл ({e}), пробую LM Studio", flush=True)
    return llm_chat(content, max_tokens=max_tokens, temperature=temperature)


def extract_json(text):
    """Достаёт первый сбалансированный {...} из ответа модели (срезает ```json обёртки)."""
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.MULTILINE).strip()
    start = text.find("{")
    if start == -1:
        raise ValueError("в ответе нет JSON")
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return json.loads(text[start:i + 1])
    raise ValueError("незакрытый JSON")


def ping():
    """Число доступных моделей LM Studio или None, если сервер недоступен."""
    try:
        r = requests.get(config.LM_MODELS_URL, timeout=5)
        return len(r.json().get("data", []))
    except Exception:
        return None


def ping_omni():
    """True, если OmniRouter отвечает и ключ принимается (моделей там тысячи — считаем признак)."""
    if not config.OMNI_KEY:
        return False
    try:
        r = requests.get(config.OMNI_BASE.rstrip("/") + "/models",
                         headers={"Authorization": f"Bearer {config.OMNI_KEY}"}, timeout=20)
        return r.ok
    except Exception:
        return False
