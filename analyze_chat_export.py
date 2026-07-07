import requests, base64, json, sys, os, re, time

sys.stdout.reconfigure(encoding='utf-8', errors='replace')

CACHE_DIR = "attachments"
MAX_IMAGE_PX = 800

def extract_text(msg):
    text = msg.get('text', '')
    if isinstance(text, str):
        return text
    parts = []
    for item in text:
        if isinstance(item, str):
            parts.append(item)
        elif isinstance(item, dict):
            parts.append(item.get('text', ''))
    return ''.join(parts)

def extract_tickers(text):
    tickers = set()
    for m in re.finditer(r'\$([A-Za-z]+)', text):
        tickers.add(m.group(1))
    for m in re.finditer(r'#(\w+)', text):
        tag = m.group(1)
        if tag.isupper() and len(tag) <= 5:
            tickers.add(tag)
    return tickers

def get_image_dims(path):
    """Get image dimensions without loading full image (rough check via file size)."""
    size_kb = os.path.getsize(path) / 1024
    return None, None, size_kb

def analyze_image(path):
    t0 = time.time()
    print(f'    [LOG] analyze_image start: {path}', flush=True)
    cache_name = os.path.basename(path) + '.json'
    cache_path = os.path.join(CACHE_DIR, cache_name)
    if os.path.exists(cache_path):
        with open(cache_path, encoding='utf-8') as f:
            cached = json.load(f)
        print(f'    [LOG] cache hit ({(time.time()-t0):.1f}s)', flush=True)
        return f'[CACHE] {cached["description"]}'

    size_kb = os.path.getsize(path) / 1024
    print(f'    [LOG] file size: {size_kb:.0f} KB', flush=True)

    if size_kb > 500:
        print(f'    [LOG] WARNING: file >500KB, may crash LM Studio', flush=True)

    print(f'    [LOG] reading file and encoding to base64...', flush=True)
    with open(path, 'rb') as f:
        b64 = base64.b64encode(f.read()).decode()
    print(f'    [LOG] base64 done ({len(b64)} chars, {(time.time()-t0):.1f}s)', flush=True)

    ext = path.rsplit('.', 1)[-1].lower()
    mime = 'image/png' if ext == 'png' else 'image/jpeg'
    payload = {
        'model': 'qwen/qwen3.6-35b-a3b',
        'messages': [{'role': 'user', 'content': [
            {'type': 'text', 'text': 'Извлеки с этого изображения все тикеры (биржевые коды), цены, целевые уровни (target), стоп-лоссы. Ответ напиши кратко, списком.'},
            {'type': 'image_url', 'image_url': {'url': f'data:{mime};base64,{b64}'}}
        ]}],
        'max_tokens': 1500
    }

    print(f'    [LOG] sending to LM Studio (model=qwen/qwen3.6-35b-a3b)...', flush=True)
    desc = None
    for attempt, model_name in enumerate([payload['model'], 'qwen3.5-9b-uncensored']):
        payload['model'] = model_name
        try:
            r = requests.post('http://192.168.2.107:1234/v1/chat/completions', json=payload, timeout=120)
            desc = r.json()['choices'][0]['message']['content']
            print(f'    [LOG] LM Studio OK (attempt {attempt+1}, {(time.time()-t0):.1f}s)', flush=True)
            break
        except Exception as e:
            print(f'    [LOG] LM Studio error (attempt {attempt+1}): {type(e).__name__}', flush=True)
            if attempt == 1:
                desc = f'Oshibka: {e}'

    if desc:
        os.makedirs(CACHE_DIR, exist_ok=True)
        with open(cache_path, 'w', encoding='utf-8') as f:
            json.dump({"file": path, "description": desc}, f, ensure_ascii=False, indent=2)
    return desc

def process_export(folder):
    jpath = os.path.join(folder, 'result.json')
    with open(jpath, 'r', encoding='utf-8') as f:
        data = json.load(f)

    messages = data.get('messages', [])
    print(f'Vsego soobshcheniy: {len(messages)}', flush=True)
    print('=' * 80, flush=True)

    for msg in messages:
        mid = msg['id']
        mtype = msg['type']
        mdate = msg.get('date', '')
        forwarded = msg.get('forwarded_from', '')
        text = extract_text(msg)
        has_photo = 'photo' in msg
        has_doc = 'document' in msg

        print(f'MSG-ID: {mid}', flush=True)
        print(f'  Type: {mtype}', flush=True)
        print(f'  Date: {mdate}', flush=True)
        if forwarded:
            print(f'  Forward: {forwarded}', flush=True)
        if mtype == 'service':
            print(f'  Action: {msg.get("action", "")}', flush=True)
            print(flush=True)
            continue

        if has_photo:
            photo_path = msg['photo']
            full_photo = os.path.join(folder, photo_path)
            print(f'  Photo: {photo_path}', flush=True)
            if os.path.exists(full_photo):
                lm = analyze_image(full_photo)
                print(f'  [LM]: {lm}', flush=True)
            else:
                print(f'  [LM]: file not found', flush=True)
        if has_doc:
            print(f'  Document: yes', flush=True)

        if text.strip():
            print(f'  Text: {text}', flush=True)
            tickers = extract_tickers(text)
            if tickers:
                print(f'  Tickers: {tickers}', flush=True)

        print(flush=True)

if __name__ == '__main__':
    folder = sys.argv[1] if len(sys.argv) > 1 else '.'
    print(f'[LOG] Start: {folder}', flush=True)
    print(f'[LOG] LM Studio check: ping http://192.168.2.107:1234/v1/models...', flush=True)
    try:
        r = requests.get('http://192.168.2.107:1234/v1/models', timeout=5)
        models = r.json().get('data', [])
        print(f'[LOG] LM Studio OK ({len(models)} models)', flush=True)
    except Exception as e:
        print(f'[LOG] LM Studio UNREACHABLE: {type(e).__name__}. Images will fail.', flush=True)
    process_export(folder)
    print(f'[LOG] Done', flush=True)
