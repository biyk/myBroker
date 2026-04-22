import argparse
import os
import requests

TOKEN = os.getenv("TG_TOKEN", "8528365131:AAGbSmhPTn02cELNNzGX7Wq0ji4pZ6BADmg")
CHAT_ID = os.getenv("TG_CHAT_ID", "-1001397075078")

PROXY = {"http": "socks5://192.168.2.136:1080", "https": "socks5://192.168.2.136:1080"}

URL = f"https://api.telegram.org/bot{TOKEN}/deleteMessage"


def delete_message(chat_id: int, message_id: int) -> bool:
    response = requests.post(URL, data={"chat_id": chat_id, "message_id": message_id}, proxies=PROXY)
    result = response.json()
    if result.get("ok"):
        print(f"Message {message_id} deleted")
        return True
    else:
        print(f"Error: {result.get('description')}")
        return False


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Delete Telegram message by ID")
    parser.add_argument("message_id", type=int, help="ID of message to delete")
    parser.add_argument("--chat-id", type=int, default=None, help="Chat ID (default: from TG_CHAT_ID env)")
    args = parser.parse_args()

    chat_id = args.chat_id if args.chat_id else int(CHAT_ID)
    delete_message(chat_id, args.message_id)