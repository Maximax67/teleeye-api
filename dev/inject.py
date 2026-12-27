"""Feeds live updates into a running dev API through the real webhook route.

    python -m dev.inject [--every 2.0] [--count 0]

Posts new messages (and sometimes edits) as the seeded bots would receive them from Telegram,
so the UI's live updates can be watched. The webhook route allows 60 updates a minute per IP.
"""

import argparse
import json
import random
import sqlite3
import time
import urllib.request
from typing import Any, Dict, Optional, Tuple

from dev.env import API_PORT, DB_PATH, WEBHOOK_SECRETS, apply_defaults

PEOPLE = {101: "Dana", 102: "Marcus", 104: "Tomás", 106: "Yuki", 108: "Lena"}
# chat id -> (type, title, bot, forum topic ids)
TARGETS: Dict[int, Tuple[str, str, int, Tuple[int, ...]]] = {
    -400123001: ("group", "Support Team", 7001, ()),
    -1001000000002: ("supergroup", "Product Updates", 7001, ()),
    -1001000000003: ("supergroup", "Engineering Forum", 7001, (3, 5, 9)),
    -1001000000005: ("supergroup", "Sales EMEA", 7002, ()),
    -400123002: ("group", "Ops War Room", 7003, ()),
}
LINES = [
    "Anyone seen this error before?",
    "Deploy finished, all green ✅",
    "Can you review my PR?",
    "Lunch?",
    "Customer says the invoice is wrong",
    "I'll take it",
    "Looks good to me 👍",
    "Rolling back, hold on",
]


def newest_id(chat_id: int) -> int:
    with sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True) as db:
        row = db.execute(
            "SELECT COALESCE(MAX(id), 0) FROM telegram_messages WHERE chat_id = ?",
            (chat_id,),
        ).fetchone()
        return int(row[0])


def post(bot_id: int, update: Dict[str, Any]) -> int:
    request = urllib.request.Request(
        f"http://127.0.0.1:{API_PORT}/api/telegram/bots/{bot_id}/webhook",
        data=json.dumps(update).encode(),
        headers={
            "Content-Type": "application/json",
            "X-Telegram-Bot-Api-Secret-Token": WEBHOOK_SECRETS[bot_id],
        },
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        return int(response.status)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--every", type=float, default=2.0)
    parser.add_argument(
        "--count", type=int, default=0, help="stop after N updates (0 = never)"
    )
    args = parser.parse_args()
    apply_defaults()

    update_id = int(time.time())
    last: Optional[Dict[str, Any]] = None
    sent = 0
    while args.count == 0 or sent < args.count:
        update_id += 1
        chat_id = random.choice(list(TARGETS))
        kind, title, bot_id, topics = TARGETS[chat_id]
        chat: Dict[str, Any] = {"id": chat_id, "type": kind, "title": title}
        if topics:
            chat["is_forum"] = True

        if last is not None and random.random() < 0.15:
            body = {
                **last,
                "text": last["text"] + " (edited)",
                "edit_date": int(time.time()),
            }
            update = {"update_id": update_id, "edited_message": body}
        else:
            sender = random.choice(list(PEOPLE))
            body = {
                "message_id": newest_id(chat_id) + 1,
                "date": int(time.time()),
                "chat": chat,
                "from": {"id": sender, "is_bot": False, "first_name": PEOPLE[sender]},
                "text": random.choice(LINES),
            }
            if topics:
                topic = random.choice(topics)
                body.update({"message_thread_id": topic, "is_topic_message": True})
            update = {"update_id": update_id, "message": body}
            last = body

        status = post(bot_id, update)
        sent += 1
        print(
            f"{status} {'edit' if 'edited_message' in update else 'new '} {title} #{body['message_id']}: {body['text']}"
        )
        time.sleep(args.every)


if __name__ == "__main__":
    main()
