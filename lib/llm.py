"""Низкий уровень работы с LLM-бэкендами.

Два сервера, у каждого своя роль:
  * LM Studio  (`llm_chat`)  — только зрение: картинки и страницы PDF без текстового слоя;
  * OmniRouter (`omni_chat`) — текст: агент-извлекатель и судья (быстрее и не греет GPU);
  * `text_chat` — диспетчер: отдаёт текст на OmniRouter, а если он недоступен —
    молча падает на LM Studio, чтобы прогон не вставал.
Агенту размышление выключают (петли без JSON), судье — оставляют всегда.
Фолбэки моделей, ретраи с паузами (сервер может быть «холодным»), парсинг JSON."""
import json
import re
import threading
import time

import requests

from . import config, metrics

# LM Studio и параллельные запросы к нему = риск краша сервера на большом вижен-
# payload. В 2-потоковом прогоне зрение обязано идти строго по очереди.
_lm_lock = threading.Lock()


def _choice_message(data):
    msg = (data.get("choices") or [{}])[0].get("message", {})
    return msg.get("content") or msg.get("reasoning_content") or ""


def llm_chat(content, max_tokens=2000, temperature=0.1):
    """POST /v1/chat/completions на LM Studio с фолбэком на запасную модель.
    content — str или list (мультимодально: текст + image_url).
    Вызовы сериализуются локом: параллельного зрения не бывает."""
    with _lm_lock:
        return _llm_chat_locked(content, max_tokens=max_tokens, temperature=temperature)


def _llm_chat_locked(content, max_tokens, temperature):
    last_err = None
    metrics.inc("lm_calls_attempted")
    for model in (config.MODEL_PRIMARY, config.MODEL_FALLBACK, config.MODEL_PRIMARY):
        payload = {
            "model": model,
            "messages": [{"role": "user", "content": content}],
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        try:
            r = requests.post(config.LM_URL, json=payload,
                              timeout=(config.LM_CONNECT_TIMEOUT, config.LM_READ_TIMEOUT))
            if r.status_code != 200:
                # тело ответа говорит полезнее кода: ООМ/перезагрузка модели/битый payload
                raise RuntimeError(f"HTTP {r.status_code}: {r.text[:300]}")
            out = _choice_message(r.json())
            if out.strip():
                metrics.inc("lm_calls_ok")
                if model != config.MODEL_PRIMARY:
                    metrics.inc("lm_fallback_used")
                return out
            last_err = "empty response"
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"
        metrics.inc("lm_errors")
        # после большого вижен-payload LM Studio часто перезагружает модель: секунды,
        # а не доли — без паузы все 3 попытки приходят в один и тот же 500
        time.sleep(5)
    raise RuntimeError(f"LM Studio недоступен: {last_err}")


def omni_chat(content, model=None, max_tokens=2000, temperature=0.1, attempts=None,
              disable_thinking=None):
    """POST /chat/completions на OmniRouter. content — str (текстовые задачи).
    Цепочка моделей: рабочая -> запасная -> рабочая. Пауза между попытками растёт:
    холодный роутер может думать минуту-две, это нормально."""
    if not config.OMNI_KEY:
        raise RuntimeError("OMNI_KEY не задан (см. .env)")
    primary = model or config.OMNI_MODEL
    chain = [primary, config.OMNI_MODEL_ALT, primary]
    total = attempts or max(3, config.MAX_LM_ATTEMPTS)
    if disable_thinking is None:
        disable_thinking = config.OMNI_DISABLE_THINKING
    url = config.OMNI_BASE.rstrip("/") + "/chat/completions"
    headers = {"Authorization": f"Bearer {config.OMNI_KEY}", "Content-Type": "application/json"}
    last_err = None
    metrics.inc("omni_calls_attempted")
    for i in range(total):
        use_model = chain[i % len(chain)]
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
                if use_model != primary:
                    metrics.inc("omni_fallback_used")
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
