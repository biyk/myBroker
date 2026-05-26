import requests
import json
import sys
import os
import base64
import io
from datetime import datetime

sys.stdout.reconfigure(encoding='utf-8', errors='replace')

CACHE_DIR = "attachments"

def load_env():
    if not os.path.exists(".env"):
        return
    with open(".env", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            key, _, val = line.partition("=")
            os.environ[key.strip()] = val.strip().strip('"').strip("'")

load_env()

TOKEN = os.getenv("BOT_TOKEN")
TARGET_USERNAME = os.getenv("TARGET_USERNAME", "biyk_im")
PROXY = os.getenv("PROXY")
LM_URL = "http://192.168.2.107:1234/v1/chat/completions"
MODEL = "qwen/qwen3.6-35b-a3b"

os.makedirs(CACHE_DIR, exist_ok=True)

proxies = {"http": PROXY, "https": PROXY} if PROXY else {}

if not TOKEN:
    print("Error: BOT_TOKEN not set in .env")
    exit(1)

r = requests.get(f"https://api.telegram.org/bot{TOKEN}/getUpdates", timeout=15, proxies=proxies)
if not r.ok:
    print(f"Error: {r.status_code} - {r.text}")
    exit(1)

updates = r.json()
if not updates.get("ok") or not updates.get("result"):
    print("No messages found.")
    exit(0)

for update in updates["result"]:
    if "message" not in update:
        continue
    msg = update["message"]
    user = msg.get("from", {})
    if user.get("username", "").lower() != TARGET_USERNAME.lower():
        continue

    photo = msg.get("photo")
    document = msg.get("document")
    caption = msg.get("caption", "")

    if not photo and not document:
        print(f"msg #{msg['message_id']}: no attachments")
        continue

    if photo:
        attach = photo[-1]
        attach_type = "photo"
        is_pdf = False
    else:
        attach = document
        mime = (attach.get("mime_type") or "").lower()
        is_pdf = mime == "application/pdf" or attach.get("file_name", "").lower().endswith(".pdf")
        attach_type = "pdf" if is_pdf else "document"

    file_id = attach["file_id"]
    file_unique_id = attach["file_unique_id"]
    cache_file = os.path.join(CACHE_DIR, f"{file_unique_id}.json")

    if os.path.exists(cache_file):
        with open(cache_file, encoding="utf-8") as f:
            cached = json.load(f)
        print(f"msg #{msg['message_id']} ({attach_type}): from cache ({file_unique_id})")
        print(f"\n  [расшифровка]:")
        for line in cached["description"].strip().split("\n"):
            print(f"    {line}")
        print()
        continue

    print(f"msg #{msg['message_id']} ({attach_type}): downloading...")

    fp = requests.get(f"https://api.telegram.org/bot{TOKEN}/getFile?file_id={file_id}", proxies=proxies, timeout=10)
    if not fp.ok:
        print(f"  getFile error: {fp.status_code}")
        continue

    fp_data = fp.json()
    if not fp_data.get("ok") or not fp_data.get("result", {}).get("file_path"):
        print(f"  getFile failed: {fp_data}")
        continue

    file_path = fp_data["result"]["file_path"]
    file_url = f"https://api.telegram.org/file/bot{TOKEN}/{file_path}"

    dl = requests.get(file_url, proxies=proxies if PROXY else None, timeout=30)
    if not dl.ok:
        print(f"  download error: {dl.status_code}")
        continue

    content_parts = []
    total_pages = 0

    if is_pdf:
        import fitz
        pdf_bytes = io.BytesIO(dl.content)
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        total_pages = len(doc)

        print(f"  file: {file_path} ({len(dl.content)} bytes, {total_pages} pages)")
        print(f"  rendering pages to images...")

        max_dim = 1400
        for page_num in range(total_pages):
            page = doc[page_num]
            rect = page.rect
            scale = min(max_dim / rect.width, max_dim / rect.height, 1.0)
            pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale))
            img_bytes = pix.tobytes("png")
            img_b64 = base64.b64encode(img_bytes).decode("utf-8")
            content_parts.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{img_b64}"}})
            print(f"    page {page_num + 1}/{total_pages} rendered ({len(img_bytes)} bytes, scale={scale:.2f})")

        doc.close()
    else:
        total_pages = 1
        content_parts.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{base64.b64encode(dl.content).decode('utf-8')}"}})
        print(f"  file: {file_path} ({len(dl.content)} bytes)")

    # Build prompt with caption context
    prompt_text = "Опиши это изображение. Если это скриншот графика или таблицы — подробно расшифруй все цифры и данные."
    if caption:
        prompt_text = f"Изображение/документ имеет подпись:\n\n{caption}\n\nПодробно опиши содержимое. Расшифруй все графики, таблицы и цифры."

    content = [{"type": "text", "text": prompt_text}] + content_parts

    print(f"  sending {len(content_parts)} page(s) to LM Studio ({MODEL})...")

    payload = {
        "model": MODEL,
        "messages": [{"role": "user", "content": content}],
        "max_tokens": 2000,
    }

    lm = requests.post(LM_URL, json=payload, timeout=300, proxies=proxies)
    if not lm.ok:
        print(f"  LM Studio error: {lm.status_code}")
        print(f"  response: {lm.text[:500]}")
        continue

    result = lm.json()
    msg_obj = result.get("choices", [{}])[0].get("message", {})
    desc = msg_obj.get("content", "") or msg_obj.get("reasoning_content", "")
    if desc:
        with open(cache_file, "w", encoding="utf-8") as f:
            json.dump({
                "file_id": file_id,
                "file_unique_id": file_unique_id,
                "file_path": file_path,
                "type": attach_type,
                "pages": total_pages,
                "description": desc,
            }, f, ensure_ascii=False, indent=2)
        print(f"\n  [расшифровка] (cached as {file_unique_id}.json):")
        for line in desc.strip().split("\n"):
            print(f"    {line}")
        print()
