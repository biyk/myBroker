"""Лечим отказ auto/tools на длинном сообщении (утёкший <think>, нет JSON).
Пробуем варианты payload'а и смотрим: валидный JSON? за сколько секунд?
"""
import json
import sys
import time

import requests

ROOT = __import__("os").path.dirname(__import__("os").path.dirname(__import__("os").path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from lib import agent, config, llm, sources  # noqa: E402

URL = config.OMNI_BASE.rstrip("/") + "/chat/completions"
HDRS = {"Authorization": f"Bearer {config.OMNI_KEY}", "Content-Type": "application/json"}
MODEL = "auto/tools"

msgs = {m["id"]: m for m in sources.load_export_messages()}
msg = msgs[1091570]          # то самое длинное сообщение, где агент сорвался в петлю
content = (f"ТЕКСТ СООБЩЕНИЯ:\n{msg['text']}\n\n"
           f"РАСПОЗНАННЫЙ ТЕКСТ ВЛОЖЕНИЯ (фото/PDF):\n(нет вложения)\n\n"
           f"{agent.EXTRACT_PROMPT}")

VARIANTS = [
    ("A: как сейчас (2000)", {"max_tokens": 2000}),
    ("B: max_tokens 4000", {"max_tokens": 4000}),
    ("C: response_format=json_object", {"max_tokens": 2000, "response_format": {"type": "json_object"}}),
    ("D: reasoning_effort=none", {"max_tokens": 2000, "reasoning_effort": "none"}),
    ("E: thinking disabled", {"max_tokens": 2000, "thinking": {"type": "disabled"}}),
    ("F: json_object + 4000", {"max_tokens": 4000, "response_format": {"type": "json_object"}}),
]

for label, extra in VARIANTS:
    payload = {"model": MODEL, "messages": [{"role": "user", "content": content}],
               "temperature": 0.1}
    payload.update(extra)
    t = time.perf_counter()
    try:
        r = requests.post(URL, headers=HDRS, json=payload, timeout=(15, 300))
        dt = time.perf_counter() - t
        if r.status_code != 200:
            print(f"{label:34} HTTP {r.status_code} за {dt:.1f}с → {r.text[:200]}")
            continue
        data = r.json()
        text = llm._choice_message(data)
        usage = data.get("usage") or {}
        try:
            parsed = llm.extract_json(text)
            sigs = parsed.get("signals") or []
            ok = (f"JSON ОК: сигналов={len(sigs)} "
                  f"{[(s.get('ticker') or s.get('name'), s.get('target')) for s in sigs]}")
        except Exception as e:
            ok = f"JSON ПРОВАЛ ({type(e).__name__}), длина ответа={len(text)}, начало: {text[:120]!r}"
        print(f"{label:34} {dt:6.1f}с  tok={usage.get('completion_tokens')}  {ok}", flush=True)
    except Exception as e:
        print(f"{label:34} ошибка {type(e).__name__}: {e}", flush=True)
    time.sleep(2)
