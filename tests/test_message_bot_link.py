"""Regression: messages must be linked to the bot per (chat_id, message_id).

Telegram message ids are only unique inside a chat. The old ``check_entities`` matched an
existing bot link on ``message_id`` alone, so a new message #N in chat B was considered
"already linked" if the same bot had ever logged #N in chat A. The message row was stored
but no ``bot_messages`` row was created, and every list endpoint (which requires that
row) hid it. With the same id in two other chats the duplicated join rows even made the
whole insert fail.
"""

import asyncio
from typing import Any, Dict, List, Set, Tuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from telegram import Message

import app.db.models  # noqa: F401  (register every table on Base.metadata)
from app.db.base import Base
from app.db.models.telegram.bot_message import BotMessage
from app.db.models.telegram.message import TelegramMessage
from app.services.telegram.entity_logger import log_object
from tests.helpers import create_bots

BOT_A = 111
BOT_B = 222


def make_message(chat_id: int, message_id: int, text: str) -> Message:
    chat_type = "private" if chat_id > 0 else "supergroup"
    data: Dict[str, Any] = {
        "message_id": message_id,
        "date": 1_700_000_000 + message_id,
        "chat": {"id": chat_id, "type": chat_type, "title": f"chat {chat_id}"},
        "from": {"id": 42, "is_bot": False, "first_name": "Ann"},
        "text": text,
    }
    return Message.de_json(data)


async def _run(
    db_url: str, steps: List[Tuple[int, Message]]
) -> Tuple[Set[Tuple[int, int]], Set[Tuple[int, int, int]]]:
    engine = create_async_engine(db_url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with session_factory() as db:
            await create_bots(db, BOT_A, BOT_B)

        for bot_id, message in steps:
            async with session_factory() as db:
                await log_object(db, message, bot_id)
                await db.commit()

        async with session_factory() as db:
            messages = {
                (row.chat_id, row.id)
                for row in (await db.execute(select(TelegramMessage))).scalars()
            }
            links = {
                (row.bot_id, row.chat_id, row.message_id)
                for row in (await db.execute(select(BotMessage))).scalars()
            }
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
        await engine.dispose()

    return messages, links


def test_same_message_id_in_another_chat_is_linked(db_url: str) -> None:
    steps = [
        (BOT_A, make_message(-1001, 10, "first chat")),
        (BOT_A, make_message(-1002, 10, "second chat, same id")),
    ]
    messages, links = asyncio.run(_run(db_url, steps))

    assert messages == {(-1001, 10), (-1002, 10)}
    assert links == {(BOT_A, -1001, 10), (BOT_A, -1002, 10)}


def test_same_message_id_in_two_other_chats_is_not_lost(db_url: str) -> None:
    steps = [
        (BOT_A, make_message(-1001, 7, "a")),
        (BOT_A, make_message(-1002, 7, "b")),
        (BOT_A, make_message(-1003, 7, "c")),
    ]
    messages, links = asyncio.run(_run(db_url, steps))

    assert messages == {(-1001, 7), (-1002, 7), (-1003, 7)}
    assert links == {(BOT_A, -1001, 7), (BOT_A, -1002, 7), (BOT_A, -1003, 7)}


def test_second_bot_gets_its_own_link_and_relogging_is_idempotent(db_url: str) -> None:
    same = make_message(-1001, 5, "seen by both bots")
    steps = [
        (BOT_A, same),
        (BOT_B, same),
        (BOT_A, same),  # replayed update: must not create duplicates or raise
        (BOT_B, make_message(-1002, 5, "other chat, same id, only bot B")),
    ]
    messages, links = asyncio.run(_run(db_url, steps))

    assert messages == {(-1001, 5), (-1002, 5)}
    assert links == {(BOT_A, -1001, 5), (BOT_B, -1001, 5), (BOT_B, -1002, 5)}
