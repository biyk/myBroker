"""Распознавание вложений (фото/PDF) через LM Studio.
Кэш: attachments/<имя файла>.json — прежнее соглашение (совместимо с lib/chat_export.py).
Фото ужимаются до IMG_MAX_DIM: 1800px — это ~31 с и перегруз модели (после него LM
сыплет 500 на соседние запросы), 1000px — ~16 с при том же качестве разбора.

PDF сначала пробуем читать текстовым слоем (PyMuPDF): это мгновенно и вообще без LM.
Слоя может не оказаться (скан, картинка, шифрованный файл) или он может быть мусорным
(битые CID-шрифты дают кракозябры) — тогда постраничный рендер в зрение, как раньше.
Решение принимает _pdf_text_layer()."""
import base64
import io
import json
import os
import time
import requests

from . import config, llm, metrics

IMG_MAX_DIM = 1000      # рабочая сторона изображения, пикселей
JPEG_QUALITY = 85

# Пороги «текстовый слой пригоден»: 80 знаков на страницу — это уже не «один водяной
# знак на листе»; 60% буквенно-цифровых символов отсекают слой, где вместо читаемого
# текста квадратикИ из битого шрифта.
PDF_TEXT_MIN_PER_PAGE = 80
PDF_TEXT_MIN_CHARS = 200
PDF_TEXT_GOOD_RATIO = 0.6


def _pdf_text_layer(path):
    """Текст PDF без LM. -> (текст, 'ok') либо ('', причина) если слой неприменим."""
    try:
        import fitz
    except ImportError:
        return "", "нет PyMuPDF"
    try:
        doc = fitz.open(path)
    except Exception as e:
        return "", f"не открылся: {type(e).__name__}"
    try:
        if doc.needs_pass:
            return "", "зашифрован"
        pages = doc.page_count or 1
        chunks = []
        for i, page in enumerate(doc, 1):
            t = (page.get_text("text") or "").strip()
            if t:
                chunks.append(f"--- страница {i} ---\n{t}")
        text = "\n\n".join(chunks)
    finally:
        doc.close()

    body = "".join(text.split())          # все пробелы внятно выкидываем
    if len(body) < max(PDF_TEXT_MIN_CHARS, PDF_TEXT_MIN_PER_PAGE * pages):
        return "", f"слоя нет: {len(body)} знаков на {pages} стр."
    good = sum(1 for ch in body if ch.isalnum()) / len(body)
    if good < PDF_TEXT_GOOD_RATIO:
        return "", f"мусорный слой: годных {good:.0%}"
    return text, "ok"


def _image_b64(path):
    """Файл картинки -> (base64, mime) с ужатием до IMG_MAX_DIM. Без Pillow — как есть."""
    try:
        from PIL import Image
    except ImportError:
        with open(path, "rb") as f:
            raw = f.read()
        ext = path.rsplit(".", 1)[-1].lower()
        return base64.b64encode(raw).decode(), "image/png" if ext == "png" else "image/jpeg"

    im = Image.open(path)
    w, h = im.size
    scale = min(IMG_MAX_DIM / max(w, h), 1.0)
    if scale < 1.0:
        im = im.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)
        metrics.inc("images_downscaled")
    buf = io.BytesIO()
    im.convert("RGB").save(buf, format="JPEG", quality=JPEG_QUALITY)
    return base64.b64encode(buf.getvalue()).decode(), "image/jpeg"


def parse_attachment(path, caption=""):
    """Локальный файл (.pdf/.jpg/.png) -> текст для агента. Повтор — из кэша без LM.
    PDF с внятным текстовым слоем вообще не трогает LM Studio."""
    t0 = time.perf_counter()
    cache_path = os.path.join(config.ATTACHMENTS_DIR, os.path.basename(path) + ".json")
    if os.path.exists(cache_path):
        try:
            with open(cache_path, encoding="utf-8") as f:
                desc = json.load(f)["description"]
            metrics.inc("attachment_cache_hits")
            print(f"      [attach] кэш {os.path.basename(path)} ({len(desc)} зн.) за {time.perf_counter()-t0:.1f}с", flush=True)
            return desc
        except Exception:
            pass

    ext = path.rsplit(".", 1)[-1].lower()
    kind = "vision"
    body = ""
    if ext == "pdf":
        body, why = _pdf_text_layer(path)
        if body:
            # текст отдаём агенту как есть, без обрезки и без LM: так полнее, чем
            # пересказ vision-модели, и дешевле
            kind = "text-layer"
            desc = (f"[текстовый слой PDF, файл {os.path.basename(path)}]\n{body}")
            metrics.inc("pdf_text_layer_hits")
            _save_cache(cache_path, path, desc, kind)
            return desc
        metrics.inc("pdf_vision_fallback")
        print(f"      [pdf] текстового слоя нет ({why}) — рендерю страницы в зрение", flush=True)

    parts = []
    if ext == "pdf":
        import fitz
        doc = fitz.open(path)
        max_dim = IMG_MAX_DIM
        for page in doc:
            rect = page.rect
            scale = min(max_dim / rect.width, max_dim / rect.height, 1.0)
            pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale))
            b64 = base64.b64encode(pix.tobytes("png")).decode()
            parts.append({"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}})
        doc.close()
    else:
        b64, mime = _image_b64(path)
        parts.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})

    prompt = ("Извлеки отсюда все тикеры (коды MOEX), цены, целевые уровни (target), "
              "стоп-лоссы, проценты доходности и названия облигаций/ОФЗ с ISIN. "
              "Если подпись к файлу: " + (caption or "(нет)"))
    metrics.inc("attachment_parses")
    print(f"      [attach] → LM vision {os.path.basename(path)} ({len(parts)} частей) ...", flush=True)
    t1 = time.perf_counter()
    desc = llm.llm_chat([{"type": "text", "text": prompt}] + parts, max_tokens=2000)
    dt = time.perf_counter() - t1
    print(f"      [attach] ← LM vision {os.path.basename(path)}: {len(desc)} зн. за {dt:.1f}с", flush=True)
    _save_cache(cache_path, path, desc, kind)
    print(f"      [attach] ✓ {os.path.basename(path)} всего за {time.perf_counter()-t0:.1f}с", flush=True)
    return desc


def _save_cache(cache_path, path, desc, kind):
    """Пишем кэш вложения; `kind` объясняет, откуда взялся текст (для отладки)."""
    os.makedirs(config.ATTACHMENTS_DIR, exist_ok=True)
    with open(cache_path, "w", encoding="utf-8") as f:
        json.dump({"file": path, "kind": kind, "description": desc},
                  f, ensure_ascii=False, indent=2)


def cached_kind(path):
    """Как файл был разобран: 'text-layer' / 'vision' (из кэша attachments/), '' — кэша нет."""
    cache_path = os.path.join(config.ATTACHMENTS_DIR, os.path.basename(path) + ".json")
    try:
        with open(cache_path, encoding="utf-8") as f:
            return json.load(f).get("kind", "")
    except Exception:
        return ""


def download_and_parse(token, proxies, file_id, caption=""):
    """Telegram file_id -> скачать в attachments/ -> parse_attachment (кэш по file_unique_id)."""
    try:
        fp = requests.get(f"{config.TG_API}/bot{token}/getFile?file_id={file_id}",
                          proxies=proxies, timeout=15).json()
        fpath = fp.get("result", {}).get("file_path")
        uid = fp.get("result", {}).get("file_unique_id", file_id)
        if not fpath:
            return ""
        os.makedirs(config.ATTACHMENTS_DIR, exist_ok=True)
        cache_path = os.path.join(config.ATTACHMENTS_DIR, uid + ".json")
        if os.path.exists(cache_path):
            with open(cache_path, encoding="utf-8") as f:
                metrics.inc("attachment_cache_hits")
                return json.load(f)["description"]
        dl = requests.get(f"{config.TG_API}/file/bot{token}/{fpath}",
                          proxies=proxies, timeout=120)
        local = os.path.join(config.ATTACHMENTS_DIR, os.path.basename(fpath))
        with open(local, "wb") as f:
            f.write(dl.content)
        desc = parse_attachment(local, caption)
        with open(cache_path, "w", encoding="utf-8") as f:   # привязка cache-ключа к uid
            json.dump({"file": local, "file_id": file_id, "kind": cached_kind(local),
                       "description": desc},
                      f, ensure_ascii=False, indent=2)
        return desc
    except Exception:
        return ""
