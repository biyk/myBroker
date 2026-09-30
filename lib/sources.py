"""Источники сообщений: export/result.json (предпочтительный) или Telegram Bot API (фолбэк).
Оба возвращают единый формат: {id, date, text, attachments, source}."""
import json
import os
from datetime import datetime

import requests

from . import attachments, config, metrics
from lib.moex.helpers import load_env


def _norm_text(raw):
    if isinstance(raw, str):
        return raw
    if isinstance(raw, list):
        out = []
        for it in raw:
            if isinstance(it, str):
                out.append(it)
            elif isinstance(it, dict):
                out.append(it.get("text", ""))
        return "".join(out)
    return ""


def load_export_messages():
    """Экспорт Telegram Desktop: text-массивы, вложения в keys file/photo (пути внутри export/)."""
    jp = os.path.join(config.EXPORT_DIR, "result.json")
    if not os.path.exists(jp):
        return []
    with open(jp, encoding="utf-8") as f:
        data = json.load(f)
    msgs = []
    for m in data.get("messages", []):
        if m.get("type") == "service":
            continue
        text = _norm_text(m.get("text", ""))
        caption = _norm_text(m.get("caption", ""))
        files = []
        for key in ("file", "photo"):
            val = m.get(key)
            candidates = val if isinstance(val, list) else [val] if isinstance(val, str) else []
            for v in candidates:
                p = os.path.join(config.EXPORT_DIR, v)
                if os.path.exists(p):
                    files.append(p)
        if not text.strip() and not files:
            continue
        msgs.append({
            "id": m.get("id"),
            "date": (m.get("date", "") or "")[:10],
            "text": (text + ("\n" + caption if caption else "")).strip(),
            "attachments": files,
            "source": "export",
        })
    metrics.inc("messages_total", len(msgs))
    return msgs


def load_telegram_messages(limit=20):
    """Фолбэк-источник: Bot API getUpdates (сначала PROXY 15s, затем direct 5s)."""
    load_env()
    token = os.getenv("BOT_TOKEN")
    target = os.getenv("TARGET_USERNAME", "biyk_im")
    proxy = os.getenv("PROXY")
    if not token:
        print("BOT_TOKEN не задан — Telegram недоступен")
        return []
    url = f"{config.TG_API}/bot{token}/getUpdates"
    configs = []
    if proxy:
        configs.append({"proxies": {"http": proxy, "https": proxy}, "timeout": 15})
    configs.append({"proxies": {}, "timeout": 5})
    upd = []
    proxies = {}
    for cfg in configs:
        try:
            r = requests.get(url, params={"timeout": 5}, **cfg)
            if r.ok:
                upd = r.json().get("result", [])
                proxies = cfg["proxies"]
                break
        except requests.RequestException:
            continue
    else:
        print("Telegram API недоступен (proxy и direct оба упали)")
        return []

    msgs = []
    for u in upd[-limit:]:
        m = u.get("message")
        if not m or m.get("from", {}).get("username", "").lower() != target.lower():
            continue
        text = m.get("text") or m.get("caption") or ""
        att_text = ""
        fid = ""
        if "document" in m:
            fid = m["document"].get("file_id", "")
        elif "photo" in m:
            fid = m["photo"][-1].get("file_id", "")
        if fid:
            print(f"    [вложение TG] file_id={fid} -> LM Studio ...", flush=True)
            att_text = attachments.download_and_parse(token, proxies, fid, text)
        msgs.append({
            "id": m.get("message_id"),
            "date": datetime.utcfromtimestamp(m.get("date", 0)).strftime("%Y-%m-%d"),
            "text": text,
            "attachments": [("telegram:" + fid, att_text)] if fid and att_text else [],
            "source": "telegram",
        })
    metrics.inc("messages_total", len(msgs))
    return msgs
