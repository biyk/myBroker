import json
import os
import re
import requests

RESULT_JSON = "ChatExport_2026-04-22/result.json"
LM_STUDIO_URL = "http://192.168.2.107:1234"

env_file = os.path.join(os.path.dirname(__file__), ".env")
if os.path.exists(env_file):
    with open(env_file) as f:
        for line in f:
            line = line.strip()
            if line and "=" in line:
                k, v = line.split("=", 1)
                os.environ[k] = v

LIMIT = int(os.getenv("LIMIT", "5"))
MODEL = os.getenv("MODEL", "meta-llama-3.1-8b-instruct")
MAX_RETRIES = 2

TEMP_DIR = "temp"
DB_FILE = "securities_db.json"
PROCESSED_FILE = "processed_ids.json"


def load_json(filepath):
    if os.path.exists(filepath):
        with open(filepath, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_json(filepath, data):
    with open(filepath, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def load_messages(filepath):
    with open(filepath, "r", encoding="utf-8") as f:
        data = json.load(f)
    return data.get("messages", [])


def clean_ticker(ticker):
    if not ticker:
        return None
    ticker = str(ticker).strip()
    ticker = ticker.lstrip("#")
    ticker = ticker.replace("MOEX:", "")
    return ticker if ticker else None


def load_prompt(identified_tickers=None, retry_errors=None):
    with open("prompts/analyze_message.txt", "r", encoding="utf-8") as f:
        prompt = f.read()

    if identified_tickers:
        securities_db = load_securities_db()
        all_synonyms = []
        for tick in identified_tickers:
            if tick in securities_db:
                all_synonyms.extend(securities_db[tick].get("синонимы", []))
        if all_synonyms:
            synonyms_str = ", ".join(all_synonyms)
            prompt += f"\n\nИЗВЕСТНЫЕ СИНОНИМЫ ИЗ БД: {synonyms_str}"

    if retry_errors:
        prompt += f"\n\nОШИБКИ ПРЕДЫДУЩЕГО ЗАПРОСА:\n{retry_errors}\nИСПРАВЬ ЭТИ ОШИБКИ И ВЕРНИ ПРАВИЛЬНЫЙ JSON:"

    return prompt


def load_processed_ids():
    return load_json(PROCESSED_FILE)


def save_processed_ids(ids):
    save_json(PROCESSED_FILE, ids)


def load_securities_db():
    return load_json(DB_FILE)


def save_securities_db(db):
    save_json(DB_FILE, db)


def validate_securities(securities, message_id):
    errors = []
    for sec in securities:
        ticker = clean_ticker(sec.get("тикер"))
        if not ticker:
            errors.append(f"MSG {message_id}: Пустой тикер")
        if sec.get("целевая_цена") is None:
            errors.append(f"MSG {message_id}: У {ticker} не указана целевая цена")
        if not sec.get("синонимы"):
            errors.append(f"MSG {message_id}: У {ticker} нет синонимов")
    return errors


def add_securities_to_db(db, securities, message_id, date):
    keys_to_remove = []
    keys_to_add = {}

    for k in list(db.keys()):
        cleaned = clean_ticker(k)
        if cleaned != k:
            keys_to_remove.append(k)
            keys_to_add[cleaned] = db[k]

    for k in keys_to_remove:
        del db[k]
    db.update(keys_to_add)

    for sec in securities:
        raw_ticker = sec.get("тикер") or sec.get("ticker")
        ticker = clean_ticker(raw_ticker)
        if not ticker:
            continue

        if ticker not in db:
            db[ticker] = {"идеи": [], "синонимы": []}

        db[ticker]["идеи"] = [idea for idea in db[ticker]["идеи"] if idea.get("message_id") != message_id]

        idea = {
            "message_id": message_id,
            "дата_публикации": sec.get("дата_публикации"),
            "целевая_цена": sec.get("целевая_цена"),
            "целевая_дата": sec.get("целевая_дата"),
            "тип": sec.get("тип")
        }

        synonyms = sec.get("синонимы", [])
        clean_synonyms = [clean_ticker(s) for s in synonyms if clean_ticker(s)]
        for syn in clean_synonyms:
            if syn and syn not in db[ticker]["синонимы"]:
                db[ticker]["синонимы"].append(syn)

        db[ticker]["идеи"].append(idea)

    return db


def analyze_message(message_text, prompt_template, message_id, retry_count=0):
    prompt = prompt_template.replace("__MESSAGE_JSON__", json.dumps(message_text, ensure_ascii=False))

    payload = {
        "model": MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.1,
        "max_tokens": 1000,
        "stream": False
    }

    response = requests.post(f"{LM_STUDIO_URL}/v1/chat/completions", json=payload, timeout=300)
    result = response.json()

    debug_path = os.path.join(TEMP_DIR, "debug_response.json")
    try:
        with open(debug_path, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
    except:
        with open(debug_path, "w") as f:
            f.write(str(result))

    try:
        content = result["choices"][0]["message"]["content"]
        content = content.strip()
        content = content.replace("```json", "").replace("```", "").strip()

        securities = json.loads(content)

        errors = validate_securities(securities, message_id)
        if errors and retry_count < MAX_RETRIES:
            print(f"  Validation errors: {errors}")
            retry_prompt = load_prompt(retry_errors="\n".join(errors))
            return analyze_message(message_text, retry_prompt, message_id, retry_count + 1)

        return securities
    except Exception as e:
        print(f"Parse error: {e}")
        if retry_count < MAX_RETRIES:
            return analyze_message(message_text, load_prompt(retry_errors=str(e)), message_id, retry_count + 1)
        pass

    return []


def main():
    messages = load_messages(RESULT_JSON)
    processed_ids = load_processed_ids()
    securities_db = load_securities_db()

    results = []
    sent_to_ai = 0

    for i, msg in enumerate(messages):
        msg_id = msg.get("id", 0)
        if msg_id <= 1:
            continue

        if str(msg_id) in processed_ids:
            print(f"Skipping message ID={msg_id} (already processed)")
            continue

        message_text = json.dumps(msg, ensure_ascii=False, indent=2)
        print(f"Processing message ID={msg_id} ({i+1}/{len(messages)})...")

        identified_tickers = []
        msg_text = str(msg.get("text", ""))
        for ticker, data in securities_db.items():
            for syn in data.get("синонимы", []):
                if syn.lower() in msg_text.lower():
                    identified_tickers.append(ticker)
                    break

        prompt_template = load_prompt(identified_tickers)

        try:
            analyzed = analyze_message(message_text, prompt_template, msg_id)
            sent_to_ai += 1

            results.append({
                "message_id": msg_id,
                "date": msg.get("date"),
                "securities": analyzed
            })

            if analyzed:
                print(f"  Found {len(analyzed)} securities")
                securities_db = add_securities_to_db(securities_db, analyzed, msg_id, msg.get("date"))
            else:
                print(f"  No securities found")

        except Exception as e:
            print(f"  Error: {e}")

        processed_ids[str(msg_id)] = True

        if LIMIT > 0 and sent_to_ai >= LIMIT:
            break

    save_json(PROCESSED_FILE, processed_ids)
    save_json(DB_FILE, securities_db)

    result_path = os.path.join(TEMP_DIR, "analyzed_messages.json")
    save_json(result_path, results)

    print(f"Done. Sent to AI: {sent_to_ai}, Processed: {len(results)}")
    print(f"Results: {result_path}")
    print(f"DB: {DB_FILE}")


if __name__ == "__main__":
    main()