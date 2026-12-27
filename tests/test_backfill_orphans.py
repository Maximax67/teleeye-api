import asyncio
from typing import Any, Dict, Set, Tuple

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from telegram import Message

import app.db.models  # noqa: F401
from app.db.base import Base
from app.db.models.telegram.bot_message import BotMessage
from app.services.telegram.entity_logger import log_object
from scripts.backfill_orphan_messages import backfill
from tests.helpers import create_bots

BOT_A, BOT_B = 111, 222


def msg(chat_id: int, message_id: int) -> Message:
    data: Dict[str, Any] = {
        "message_id": message_id,
        "date": 1_700_000_000 + message_id,
        "chat": {"id": chat_id, "type": "supergroup", "title": str(chat_id)},
        "from": {"id": 42, "is_bot": False, "first_name": "Ann"},
        "text": "x",
    }
    return Message.de_json(data)


async def _links(db: AsyncSession) -> Set[Tuple[int, int, int]]:
    rows = (await db.execute(select(BotMessage))).scalars()
    return {(r.bot_id, r.chat_id, r.message_id) for r in rows}


async def _scenario(db_url: str) -> None:
    engine = create_async_engine(db_url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async with sessions() as db:
        await create_bots(db, BOT_A, BOT_B)
        # chat -1: single bot, message 2 becomes an orphan
        await log_object(db, msg(-1, 1), BOT_A)
        await log_object(db, msg(-1, 2), BOT_A)
        # chat -2: two bots, message 2 becomes an orphan (ambiguous)
        await log_object(db, msg(-2, 1), BOT_A)
        await log_object(db, msg(-2, 1), BOT_B)
        await log_object(db, msg(-2, 2), BOT_A)
        # chat -3: every link lost -> cannot be inferred
        await log_object(db, msg(-3, 1), BOT_A)
        await db.commit()
        await db.execute(
            delete(BotMessage).where(
                (BotMessage.chat_id == -1) & (BotMessage.message_id == 2)
            )
        )
        await db.execute(
            delete(BotMessage).where(
                (BotMessage.chat_id == -2) & (BotMessage.message_id == 2)
            )
        )
        await db.execute(delete(BotMessage).where(BotMessage.chat_id == -3))
        await db.commit()

    async with sessions() as db:
        before = await _links(db)
        report = await backfill(db, all_bots=False, dry_run=True)
        assert report["orphan_messages"] == 3
        assert report["in_single_bot_chats"] == 1
        assert report["in_multi_bot_chats"] == 1
        assert report["in_chats_without_any_bot"] == 1
        assert report["bot_links_created"] == 0
        assert await _links(db) == before  # dry run writes nothing

    async with sessions() as db:
        report = await backfill(db, all_bots=False, dry_run=False)
        assert report["bot_links_created"] == 1
        links = await _links(db)
        assert (BOT_A, -1, 2) in links
        assert not {k for k in links if k[1] == -2 and k[2] == 2}

    async with sessions() as db:
        report = await backfill(db, all_bots=True, dry_run=False)
        assert report["bot_links_created"] == 2
        links = await _links(db)
        assert {(BOT_A, -2, 2), (BOT_B, -2, 2)} <= links
        assert not {k for k in links if k[1] == -3}

    async with sessions() as db:  # idempotent
        report = await backfill(db, all_bots=True, dry_run=False)
        assert report["bot_links_created"] == 0
        assert report["orphan_messages"] == 1

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()


def test_backfill(db_url: str) -> None:
    asyncio.run(_scenario(db_url))
