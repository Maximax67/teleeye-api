"""A tiny fake of the Telegram Bot API for local development.

Serves what TeleEye calls: getMe, getChat (avatars), getFile + file downloads (placeholder
media from dev.media), sendMessage (ids continue after the newest message in the dev database)
and the webhook methods. Run:  uvicorn dev.fake_telegram:app --port 8081
"""

import json
from urllib.parse import parse_qsl
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Route

from dev import media
from dev.env import BOTS, DATA, DB_PATH
import os

WORLD = DATA / "world.json"
_sent: Dict[int, int] = {}


def world() -> Dict[str, Any]:
    return (
        json.loads(WORLD.read_text()) if WORLD.exists() else {"chats": {}, "users": {}}
    )


def fail(code: int, description: str) -> JSONResponse:
    return JSONResponse(
        {"ok": False, "error_code": code, "description": description}, status_code=code
    )


async def params_of(request: Request) -> Dict[str, Any]:
    params: Dict[str, Any] = dict(request.query_params)
    content_type = request.headers.get("content-type", "")
    body = await request.body()
    if body and "json" in content_type:
        params.update(json.loads(body))
    elif body:  # PTB sends application/x-www-form-urlencoded
        params.update(dict(parse_qsl(body.decode())))

    for key, value in list(params.items()):
        if isinstance(value, str) and value[:1] in "{[":
            try:
                params[key] = json.loads(value)
            except ValueError:
                pass

    return params


def photo_of(owner_id: int) -> Dict[str, str]:
    small, big = f"avatar-{abs(owner_id)}", f"avatarbig-{abs(owner_id)}"
    return {
        "small_file_id": f"{small}.jpg",
        "small_file_unique_id": small,
        "big_file_id": f"{big}.jpg",
        "big_file_unique_id": big,
    }


def chat_info(chat_id: int) -> Dict[str, Any]:
    known = world()
    entry = known["chats"].get(str(chat_id)) or known["users"].get(str(chat_id))
    if entry is None:
        kind = "private" if chat_id > 0 else "supergroup"
        entry = {
            "type": kind,
            "title" if chat_id < 0 else "first_name": f"Chat {chat_id}",
        }

    info: Dict[str, Any] = {
        "id": chat_id,
        "type": entry.get("type", "private"),
        "accent_color_id": abs(chat_id) % 7,
        "max_reaction_count": 11,
        "accepted_gift_types": {
            "unlimited_gifts": False,
            "limited_gifts": False,
            "unique_gifts": False,
            "premium_subscription": False,
            "gifts_from_channels": False,
        },
    }
    for field in ("title", "username", "first_name", "last_name", "is_forum"):
        if entry.get(field) is not None:
            info[field] = entry[field]
    if entry.get("avatar"):
        info["photo"] = photo_of(chat_id)

    return info


def next_message_id(chat_id: int) -> int:
    newest = 0
    path = Path(os.environ.get("DEV_DB_PATH", str(DB_PATH)))
    if path.exists():
        with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as db:
            row = db.execute(
                "SELECT COALESCE(MAX(id), 0) FROM telegram_messages WHERE chat_id = ?",
                (chat_id,),
            ).fetchone()
            newest = int(row[0])

    _sent[chat_id] = max(newest, _sent.get(chat_id, 0)) + 1
    return _sent[chat_id]


async def api(request: Request) -> Response:
    token, method = request.path_params["token"], request.path_params["method"]
    bot_id = int(token.split(":", 1)[0]) if token.split(":", 1)[0].isdigit() else 0
    if bot_id not in BOTS or BOTS[bot_id][0] != token:
        return fail(401, "Unauthorized")

    params = await params_of(request)
    _, first_name, username = BOTS[bot_id]

    if method == "getMe":
        return ok(
            {
                "id": bot_id,
                "is_bot": True,
                "first_name": first_name,
                "username": username,
                "can_join_groups": True,
                "can_read_all_group_messages": False,
                "supports_inline_queries": False,
                "can_connect_to_business": False,
                "has_main_web_app": False,
            }
        )
    if method == "getChat":
        return ok(chat_info(int(params["chat_id"])))
    if method == "getFile":
        file_id = str(params["file_id"])
        path = media.ensure(file_id)
        if path is None:
            return fail(400, "Bad Request: wrong file_id")
        return ok(
            {
                "file_id": file_id,
                "file_unique_id": file_id.rsplit(".", 1)[0],
                "file_size": path.stat().st_size,
                "file_path": f"media/{file_id}",
            }
        )
    if method == "sendMessage":
        chat_id = int(params["chat_id"])
        chat = chat_info(chat_id)
        sent: Dict[str, Any] = {
            "message_id": next_message_id(chat_id),
            "date": int(time.time()),
            "chat": {
                k: chat[k]
                for k in ("id", "type", "title", "first_name", "is_forum")
                if k in chat
            },
            "from": {
                "id": bot_id,
                "is_bot": True,
                "first_name": first_name,
                "username": username,
            },
            "text": params["text"],
        }
        if params.get("message_thread_id"):
            sent["message_thread_id"] = int(params["message_thread_id"])
            sent["is_topic_message"] = True
        reply = params.get("reply_parameters") or {}
        if isinstance(reply, dict) and reply.get("message_id"):
            sent["reply_to_message"] = {
                "message_id": int(reply["message_id"]),
                "date": sent["date"] - 60,
                "chat": sent["chat"],
            }
        return ok(sent)
    if method in ("setWebhook", "deleteWebhook"):
        return ok(True)
    if method == "getWebhookInfo":
        return ok(
            {
                "url": "",
                "has_custom_certificate": False,
                "pending_update_count": 0,
                "max_connections": 40,
            }
        )

    return fail(404, f"Not Found: method {method} is not part of the fake")


def ok(result: Any) -> JSONResponse:
    return JSONResponse({"ok": True, "result": result})


async def download(request: Request) -> Response:
    file_id = request.path_params["path"].removeprefix("media/")
    path = media.ensure(file_id)
    if path is None:
        return Response(status_code=404)

    return FileResponse(path, media_type=media.mime_of(file_id))


app = Starlette(
    routes=[
        Route("/bot{token}/{method}", api, methods=["GET", "POST"]),
        Route("/file/bot{token}/{path:path}", download),
    ]
)
