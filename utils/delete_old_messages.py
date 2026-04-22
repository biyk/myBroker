import json
import os
from datetime import datetime, timedelta
import requests

RESULT_JSON = "ChatExport_2026-04-22/result.json"

TOKEN = os.getenv("TG_TOKEN", "8528365131:AAGbSmhPTn02cELNNzGX7Wq0ji4pZ6BADmg")
CHAT_ID = os.getenv("TG_CHAT_ID", "-1001397075078")

PROXY = {"http": "socks5://192.168.2.136:1080", "https": "socks5://192.168.2.136:1080"}

URL = f"https://api.telegram.org/bot{TOKEN}/deleteMessage"

ONE_YEAR_AGO = datetime(2026, 4, 22) - timedelta(days=365)


def load_messages(filepath):
    with open(filepath, "r", encoding="utf-8") as f:
        data = json.load(f)
    return data.get("messages", [])


def is_old_message(msg):
    if msg.get("id", 0) <= 1:
        return False
    date_str = msg.get("date")
    if not date_str:
        return False
    msg_date = datetime.fromisoformat(date_str.replace("Z", "+00:00"))
    return msg_date.replace(tzinfo=None) < ONE_YEAR_AGO


def get_old_messages(messages):
    return [m for m in messages if is_old_message(m)]


def delete_message(chat_id, message_id):
    response = requests.post(URL, data={"chat_id": chat_id, "message_id": message_id}, proxies=PROXY)
    return response.json()


def main():
    messages = load_messages(RESULT_JSON)
    old_msgs = get_old_messages(messages)

    print(f"Total messages: {len(messages)}")
    print(f"Old messages (id > 1, date < 2025-04-22): {len(old_msgs)}")
    print()

    if old_msgs:
        oldest = old_msgs[0]
        newest_old = old_msgs[-1]
        print(f"Oldest old: ID={oldest['id']}, Date={oldest.get('date')}")
        print(f"Newest old: ID={newest_old['id']}, Date={newest_old.get('date')}")
    print()

    print("First 10 old messages to delete:")
    for i, msg in enumerate(old_msgs[:10]):
        print(f"  ID: {msg['id']}, Date: {msg.get('date')}")

    print()
    print("Testing with message ID: 2026 (2025-03-27)")
    result = delete_message(int(CHAT_ID), 2026)
    print(f"Result: {result}")


if __name__ == "__main__":
    main()