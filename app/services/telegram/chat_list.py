"""The chat list: query, pagination and the ``ChatDto`` fields added by API v2."""

from collections.abc import Sequence
from typing import Any

from sqlalchemy import and_, exists, func, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, joinedload

from app.core.enums import ChatType, UserBotRole
from app.core.settings import settings
from app.db.models.telegram.bot import Bot
from app.db.models.telegram.bot_message import BotMessage
from app.db.models.telegram.chat import TelegramChat
from app.db.models.telegram.chat_folder import ChatFolderItem
from app.db.models.telegram.chat_preference import ChatPreference
from app.db.models.telegram.message import TelegramMessage
from app.db.models.user_bot import UserBot
from app.services.telegram.access import (
    Access,
    bot_condition,
    chat_has_visible_message,
)
from app.services.telegram.chats import serialize_message
from app.services.telegram.organizer import epoch, load_preferences
from app.services.telegram.read_state import (
    chat_total,
    load_pointers,
    unread_counts,
)

ChatRow = tuple[TelegramChat, TelegramMessage]


def parse_chat_types(chat_types: str | None) -> list[ChatType]:
    """Comma-separated chat types; unknown names are ignored."""
    result: list[ChatType] = []
    for raw in (chat_types or "").split(","):
        try:
            result.append(ChatType(raw.strip()))
        except ValueError:
            continue

    return result


def _like_pattern(search: str) -> str:
    escaped = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _filters(
    access: Access,
    chat_ids: Sequence[int] | None,
    chat_types: Sequence[ChatType],
    search: str | None,
    archived: bool | None,
    folder_id: int | None,
) -> list[Any]:
    tc = TelegramChat
    conditions: list[Any] = []
    if chat_ids is not None:
        conditions.append(tc.id.in_(list(chat_ids)))
    if archived is not None:
        preference = aliased(ChatPreference)
        is_archived = (
            exists()
            .where(
                preference.user_id == access.user_id,
                preference.chat_id == tc.id,
                preference.is_archived.is_(True),
            )
            .correlate(tc)
        )
        conditions.append(is_archived if archived else ~is_archived)
    if folder_id is not None:
        conditions.append(
            tc.id.in_(
                select(ChatFolderItem.chat_id).where(
                    ChatFolderItem.folder_id == folder_id
                )
            )
        )
    if chat_types:
        conditions.append(tc.type.in_(list(chat_types)))
    if search:
        pattern = _like_pattern(search)
        conditions.append(
            or_(
                tc.title.ilike(pattern, escape="\\"),
                tc.username.ilike(pattern, escape="\\"),
                tc.first_name.ilike(pattern, escape="\\"),
                tc.last_name.ilike(pattern, escape="\\"),
            )
        )

    return conditions


async def list_chat_rows(
    db: AsyncSession,
    access: Access,
    *,
    chat_ids: Sequence[int] | None = None,
    chat_types: Sequence[ChatType] = (),
    search: str | None = None,
    archived: bool | None = None,
    folder_id: int | None = None,
    offset: int = 0,
    limit: int = 50,
) -> tuple[int, list[ChatRow]]:
    """Chats with at least one visible message: the caller's pinned chats (latest pin
    first), then the rest by newest last message.

    ``archived`` keeps only archived (True) or only other chats (False); ``folder_id``
    must be a folder of the caller (check before).

    The newest visible message of a chat is found with a correlated ``max(message_id)`` that
    walks the ``(chat_id, message_id)`` index backwards, so the cost is per chat, not per
    message. Messages are matched on ``(chat_id, id)`` - ids repeat across chats.
    """
    tc = TelegramChat
    bm = aliased(BotMessage)
    last_msg = aliased(TelegramMessage)

    last_id = (
        select(func.max(bm.message_id))
        .where(bm.chat_id == tc.id, bot_condition(access, bm.bot_id))
        .correlate(tc)
        .scalar_subquery()
    )
    conditions = _filters(access, chat_ids, chat_types, search, archived, folder_id)
    pin = aliased(ChatPreference)

    total = (
        await db.execute(
            select(func.count())
            .select_from(tc)
            .where(chat_has_visible_message(access, tc.id), *conditions)
        )
    ).scalar_one()

    stmt = (
        select(tc, last_msg)
        .join(last_msg, and_(last_msg.chat_id == tc.id, last_msg.id == last_id))
        .outerjoin(pin, and_(pin.chat_id == tc.id, pin.user_id == access.user_id))
        .where(*conditions)
        .options(
            joinedload(last_msg.from_user),
            joinedload(last_msg.sender_chat),
            joinedload(last_msg.sender_business_bot),
        )
        .order_by(pin.pinned_at.desc().nulls_last(), last_msg.date.desc(), tc.id.desc())
        .offset(offset)
        .limit(limit)
    )
    rows = (await db.execute(stmt)).unique().all()

    return int(total), [(chat, message) for chat, message in rows]


async def chat_bot_ids(
    db: AsyncSession, access: Access, chat_ids: Sequence[int]
) -> dict[int, list[int]]:
    """Visible bots that logged messages in each chat (one index probe per chat and bot)."""
    if not chat_ids:
        return {}

    bm = aliased(BotMessage)
    stmt = (
        select(TelegramChat.id, Bot.id)
        .select_from(TelegramChat)
        .join(Bot, true())
        .where(
            TelegramChat.id.in_(list(chat_ids)),
            bot_condition(access, Bot.id),
            exists()
            .where(bm.bot_id == Bot.id, bm.chat_id == TelegramChat.id)
            .correlate(TelegramChat, Bot),
        )
    )

    out: dict[int, list[int]] = {}
    for chat_id, bot_id in (await db.execute(stmt)).all():
        out.setdefault(int(chat_id), []).append(int(bot_id))

    return {chat_id: sorted(ids) for chat_id, ids in out.items()}


async def sendable_bot_ids(db: AsyncSession, access: Access) -> set[int] | None:
    """Bots the caller may send with: ``None`` = every bot (admin/god), else a set.

    Owners of a bot may send with it; viewers only when ``VIEWERS_CAN_SEND`` is on.
    """
    if access.is_admin:
        return None

    stmt = select(UserBot.bot_id).where(UserBot.user_id == access.user_id)
    if not settings.VIEWERS_CAN_SEND:
        stmt = stmt.where(UserBot.role == UserBotRole.OWNER)

    return {int(b) for b in (await db.execute(stmt)).scalars().all()}


async def build_chat_dtos(
    db: AsyncSession, access: Access, rows: Sequence[ChatRow]
) -> list[dict[str, Any]]:
    """``ChatDto`` dicts (see docs/API_CONTRACT.md section 1) for the given rows."""
    chat_ids = [chat.id for chat, _ in rows]
    pointers = await load_pointers(db, access.user_id, chat_ids)
    unread = await unread_counts(
        db,
        access,
        [
            (chat.id, bool(chat.is_forum), message.id)
            for chat, message in rows
            if pointers.get(chat.id)
        ],
        pointers,
    )
    bots_of_chat = await chat_bot_ids(db, access, chat_ids)
    sendable = await sendable_bot_ids(db, access)
    preferences = await load_preferences(db, access.user_id, chat_ids)

    items: list[dict[str, Any]] = []
    for chat, message in rows:
        bot_ids = bots_of_chat.get(chat.id, [])
        send_ids = [b for b in bot_ids if sendable is None or b in sendable]

        data = chat.to_dict()
        data["last_message"] = serialize_message(message)
        data["read_messages"] = [
            {"message_thread_id": thread, "message_id": pointer}
            for thread, pointer in sorted(pointers.get(chat.id, {}).items())
        ]
        data["unread_count"] = chat_total(unread.get(chat.id, {}))
        data["bot_ids"] = bot_ids
        data["send_bot_ids"] = send_ids
        data["can_send"] = bool(send_ids)
        preference = preferences.get(chat.id)
        data["pinned_at"] = (
            epoch(preference.pinned_at) if preference and preference.pinned_at else None
        )
        data["is_archived"] = bool(preference and preference.is_archived)
        items.append(data)

    return items
