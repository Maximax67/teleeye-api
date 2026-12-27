"""Paging through the visible messages of a chat (API contract v2, section 4.4)."""

from typing import Any, Dict, List, Optional, Sequence, Tuple

from sqlalchemy import ColumnElement, exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.telegram.bot_message import BotMessage
from app.db.models.telegram.chat import TelegramChat
from app.db.models.telegram.message import TelegramMessage
from app.services.telegram.access import (
    Access,
    bot_condition,
    chat_has_visible_message,
    thread_scope,
    visible_message,
)
from app.services.telegram.chats import get_message_options, serialize_message

tm = TelegramMessage


async def chat_is_forum(
    db: AsyncSession, access: Access, chat_id: int
) -> Optional[bool]:
    """``is_forum`` of the chat; None when the caller can see no message of it (404)."""
    row = (
        await db.execute(
            select(TelegramChat.is_forum).where(
                TelegramChat.id == chat_id,
                chat_has_visible_message(access, TelegramChat.id),
            )
        )
    ).first()

    return None if row is None else bool(row[0])


async def attach_bot_ids(
    db: AsyncSession, access: Access, chat_id: int, message_ids: Sequence[int]
) -> Dict[int, List[int]]:
    """Visible bots that logged each message (one grouped query)."""
    if not message_ids:
        return {}

    bm = BotMessage
    rows = await db.execute(
        select(bm.message_id, bm.bot_id).where(
            bm.chat_id == chat_id,
            bm.message_id.in_(list(message_ids)),
            bot_condition(access, bm.bot_id),
        )
    )
    out: Dict[int, List[int]] = {}
    for message_id, bot_id in rows.all():
        out.setdefault(int(message_id), []).append(int(bot_id))

    return {message_id: sorted(ids) for message_id, ids in out.items()}


def scope_conditions(
    access: Access, chat_id: int, is_forum: bool, thread_id: Optional[int]
) -> List[ColumnElement[bool]]:
    conditions = [tm.chat_id == chat_id, visible_message(access, tm)]
    if thread_id is not None:
        conditions.append(thread_scope(is_forum, thread_id, tm))

    return conditions


async def _any(db: AsyncSession, conditions: Sequence[ColumnElement[bool]]) -> bool:
    return bool((await db.execute(select(exists().where(*conditions)))).scalar())


async def _page(
    db: AsyncSession,
    conditions: Sequence[ColumnElement[bool]],
    bound: ColumnElement[bool],
    n: int,
    *,
    newest_first: bool,
) -> Tuple[List[TelegramMessage], bool]:
    """Up to ``n`` messages next to ``bound``, closest first, and whether more exist beyond."""
    if n <= 0:
        return [], await _any(db, [*conditions, bound])

    stmt = (
        select(tm)
        .where(*conditions, bound)
        .options(*get_message_options())
        .order_by(tm.id.desc() if newest_first else tm.id.asc())
        .limit(n + 1)
    )
    rows = list((await db.execute(stmt)).scalars().unique().all())

    return rows[:n], len(rows) > n


async def fetch_window(
    db: AsyncSession,
    access: Access,
    chat_id: int,
    is_forum: bool,
    thread_id: Optional[int],
    *,
    limit: int,
    before_id: Optional[int] = None,
    after_id: Optional[int] = None,
    around_id: Optional[int] = None,
) -> Dict[str, Any]:
    """``MessagesPage``: items oldest first, with exact ``has_more_older``/``has_more_newer``."""
    conditions = scope_conditions(access, chat_id, is_forum, thread_id)

    older: List[TelegramMessage] = []
    newer: List[TelegramMessage] = []
    has_older = False
    has_newer = False

    if around_id is not None:
        half = limit // 2
        older, has_older = await _page(
            db, conditions, tm.id <= around_id, half, newest_first=True
        )
        newer, has_newer = await _page(
            db, conditions, tm.id > around_id, limit - half, newest_first=False
        )
    elif after_id is not None:
        newer, has_newer = await _page(
            db, conditions, tm.id > after_id, limit, newest_first=False
        )
        has_older = await _any(db, [*conditions, tm.id <= after_id])
    elif before_id is not None:
        older, has_older = await _page(
            db, conditions, tm.id < before_id, limit, newest_first=True
        )
        has_newer = await _any(db, [*conditions, tm.id >= before_id])
    else:
        older, has_older = await _page(
            db, conditions, tm.id > 0, limit, newest_first=True
        )

    ordered = [*reversed(older), *newer]
    bots = await attach_bot_ids(db, access, chat_id, [m.id for m in ordered])

    items: List[Dict[str, Any]] = []
    for message in ordered:
        data = serialize_message(message)
        data["bot_ids"] = bots.get(message.id, [])
        items.append(data)

    return {"items": items, "has_more_older": has_older, "has_more_newer": has_newer}


async def get_message(
    db: AsyncSession, access: Access, chat_id: int, message_id: int
) -> Optional[Dict[str, Any]]:
    row = (
        await db.execute(
            select(tm)
            .where(
                tm.chat_id == chat_id, tm.id == message_id, visible_message(access, tm)
            )
            .options(*get_message_options())
        )
    ).scalar_one_or_none()
    if row is None:
        return None

    data = serialize_message(row)
    data["bot_ids"] = (await attach_bot_ids(db, access, chat_id, [message_id])).get(
        message_id, []
    )

    return data
