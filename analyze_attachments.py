import requests
import json
import sys
import os
import base64
import io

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
PROXY = os.getenv("PROXY")
LM_URL = "http://192.168.2.107:1234/v1/chat/completions"
MODEL = "qwen/qwen3.6-35b-a3b"

os.makedirs(CACHE_DIR, exist_ok=True)

proxies = {"http": PROXY, "https": PROXY} if PROXY else {}

if not TOKEN:
    print("Error: BOT_TOKEN not set in .env")
    exit(1)

if len(sys.argv) < 2:
    print("Usage: python analyze_attachments.py FILE_ID [caption]")
    exit(1)

file_id = sys.argv[1]
caption = sys.argv[2] if len(sys.argv) > 2 else ""

# ---- get file path from Telegram ----
fp = requests.get(
    f"https://api.telegram.org/bot{TOKEN}/getFile?file_id={file_id}",
    proxies=proxies, timeout=10
)
if not fp.ok:
    print(f"getFile error: {fp.status_code}")
    exit(1)

fp_data = fp.json()
if not fp_data.get("ok") or not fp_data.get("result", {}).get("file_path"):
    print(f"getFile failed: {fp_data}")
    exit(1)

file_path = fp_data["result"]["file_path"]
file_unique_id = fp_data["result"]["file_unique_id"]
cache_file = os.path.join(CACHE_DIR, f"{file_unique_id}.json")

# ---- check cache ----
if os.path.exists(cache_file):
    with open(cache_file, encoding="utf-8") as f:
        cached = json.load(f)
    print(f"from cache ({file_unique_id})")
    print(cached["description"])
    exit(0)

# ---- download file ----
dl = requests.get(
    f"https://api.telegram.org/file/bot{TOKEN}/{file_path}",
    proxies=proxies if PROXY else None, timeout=60
)
if not dl.ok:
    print(f"download error: {dl.status_code}")
    exit(1)

# ---- detect PDF or image ----
is_pdf = file_path.lower().endswith(".pdf")
content_parts = []

if is_pdf:
    import fitz
    pdf_bytes = io.BytesIO(dl.content)
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    total_pages = len(doc)
    print(f"PDF: {file_path} ({len(dl.content)} bytes, {total_pages} pages)")
    max_dim = 1400
    for page_num in range(total_pages):
        page = doc[page_num]
        rect = page.rect
        scale = min(max_dim / rect.width, max_dim / rect.height, 1.0)
        pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale))
        img_bytes = pix.tobytes("png")
        img_b64 = base64.b64encode(img_bytes).decode("utf-8")
        content_parts.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{img_b64}"}})
    doc.close()
else:
    content_parts.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{base64.b64encode(dl.content).decode('utf-8')}"}})
    print(f"Image: {file_path} ({len(dl.content)} bytes)")

# ---- build prompt ----
prompt_text = "Опиши это изображение. Если это скриншот графика или таблицы — подробно расшифруй все цифры и данные."
if caption:
    prompt_text = f"Изображение/документ имеет подпись:\n\n{caption}\n\nПодробно опиши содержимое. Расшифруй все графики, таблицы и цифры."

content = [{"type": "text", "text": prompt_text}] + content_parts

print(f"sending {len(content_parts)} page(s) to LM Studio ({MODEL})...")

payload = {
    "model": MODEL,
    "messages": [{"role": "user", "content": content}],
    "max_tokens": 2000,
}

lm = requests.post(LM_URL, json=payload, timeout=600, proxies=proxies)
if not lm.ok:
    print(f"LM Studio error: {lm.status_code}")
    exit(1)

result = lm.json()
msg_obj = result.get("choices", [{}])[0].get("message", {})
desc = msg_obj.get("content", "") or msg_obj.get("reasoning_content", "")

if not desc:
    print("Empty response from LM Studio")
    exit(1)

with open(cache_file, "w", encoding="utf-8") as f:
    json.dump({
        "file_id": file_id,
        "file_unique_id": file_unique_id,
        "file_path": file_path,
        "type": "pdf" if is_pdf else "photo",
        "pages": total_pages if is_pdf else 1,
        "description": desc,
    }, f, ensure_ascii=False, indent=2)

print(desc)
