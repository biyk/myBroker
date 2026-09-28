"""Фото, которые LM Studio отверг с HTTP 500: ищем рабочий размер по максимуму стороны."""
import base64
import io
import os
import sys
import time

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from PIL import Image  # noqa: E402
import requests  # noqa: E402

from lib import config  # noqa: E402

EXP = os.path.join(ROOT, "export")
FILES = ["photo_1@18-08-2026_20-30-08.jpg", "photo_2@18-08-2026_20-30-08.jpg",
         "photo_3@18-08-2026_21-24-37.jpg", "photo_4@18-08-2026_21-24-37.jpg"]


def find(name):
    for dirpath, _dirs, files in os.walk(EXP):
        if name in files:
            return os.path.join(dirpath, name)
    return None


def b64_at(path, max_dim):
    im = Image.open(path)
    w, h = im.size
    scale = min(max_dim / w, max_dim / h, 1.0)
    if scale < 1.0:
        im = im.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)
    buf = io.BytesIO()
    im.convert("RGB").save(buf, format="JPEG", quality=85)
    return buf.getvalue(), im.size if scale < 1.0 else (w, h)


def lm_call(b64_bytes, mime="image/jpeg"):
    payload = {
        "model": config.MODEL_PRIMARY,
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": "Одним предложением: что на картинке (компания, цифры, таргеты)?"},
            {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64_bytes}"}}]}],
        "max_tokens": 300, "temperature": 0.1,
    }
    t = time.perf_counter()
    r = requests.post(config.LM_URL, json=payload, timeout=(15, 300))
    dt = time.perf_counter() - t
    if r.status_code != 200:
        return dt, f"HTTP {r.status_code}: {r.text[:200]}"
    msg = (r.json().get("choices") or [{}])[0].get("message", {})
    return dt, ((msg.get("content") or msg.get("reasoning_content") or "")[:200])


for name in FILES:
    p = find(name)
    if not p:
        print(f"{name}: файл не найден в export/")
        continue
    im = Image.open(p)
    print(f"\n=== {name}  оригинал {im.size[0]}x{im.size[1]}, {os.path.getsize(p) // 1024} КБ ===")
    for max_dim in (999999, 1200, 1000, 800):
        data, dims = b64_at(p, max_dim)
        label = "оригинал" if max_dim == 999999 else f"до {max_dim}px"
        dt, res = lm_call(base64.b64encode(data).decode())
        print(f"  {label:10} -> {dims[0]}x{dims[1]}, {len(data) // 1024} КБ, {dt:.1f}с: {res}")
        time.sleep(2)
