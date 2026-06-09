import requests, base64, json, sys, os, re

CACHE_DIR = "attachments"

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

def analyze_image(path):
    cache_name = os.path.basename(path) + '.json'
    cache_path = os.path.join(CACHE_DIR, cache_name)
    if os.path.exists(cache_path):
        with open(cache_path, encoding='utf-8') as f:
            cached = json.load(f)
        return f'[CACHE] {cached["description"]}'

    with open(path, 'rb') as f:
        b64 = base64.b64encode(f.read()).decode()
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
    try:
        r = requests.post('http://192.168.2.107:1234/v1/chat/completions', json=payload, timeout=300)
        desc = r.json()['choices'][0]['message']['content']
    except Exception as e:
        payload['model'] = 'qwen3.5-9b-uncensored'
        try:
            r = requests.post('http://192.168.2.107:1234/v1/chat/completions', json=payload, timeout=300)
            desc = r.json()['choices'][0]['message']['content']
        except Exception as e2:
            return f'Oshibka: {e} | Fallback: {e2}'

    os.makedirs(CACHE_DIR, exist_ok=True)
    with open(cache_path, 'w', encoding='utf-8') as f:
        json.dump({"file": path, "description": desc}, f, ensure_ascii=False, indent=2)
    return desc

def process_export(folder):
    jpath = os.path.join(folder, 'result.json')
    with open(jpath, 'r', encoding='utf-8') as f:
        data = json.load(f)

    messages = data.get('messages', [])
    print(f'Vsego soobshcheniy: {len(messages)}')
    print('=' * 80)

    for msg in messages:
        mid = msg['id']
        mtype = msg['type']
        mdate = msg.get('date', '')
        forwarded = msg.get('forwarded_from', '')
        text = extract_text(msg)
        has_photo = 'photo' in msg
        has_doc = 'document' in msg

        print(f'MSG-ID: {mid}')
        print(f'  Type: {mtype}')
        print(f'  Date: {mdate}')
        if forwarded:
            print(f'  Forward: {forwarded}')
        if mtype == 'service':
            print(f'  Action: {msg.get("action", "")}')
            print()
            continue

        if has_photo:
            photo_path = msg['photo']
            full_photo = os.path.join(folder, photo_path)
            print(f'  Photo: {photo_path}')
            if os.path.exists(full_photo):
                lm = analyze_image(full_photo)
                print(f'  [LM]: {lm}')
            else:
                print(f'  [LM]: file not found')
        if has_doc:
            print(f'  Document: yes')

        if text.strip():
            display = text[:500] + '...' if len(text) > 500 else text
            print(f'  Text: {display}')
            tickers = extract_tickers(text)
            if tickers:
                print(f'  Tickers: {tickers}')

        print()

if __name__ == '__main__':
    folder = sys.argv[1] if len(sys.argv) > 1 else '.'
    process_export(folder)
