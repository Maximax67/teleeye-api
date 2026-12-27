"""Who may see which messages (API contract v2, sections 0 and 2).

This module is the single place that builds the visibility predicate, so every
endpoint (lists, single message, read state, threads, chats, sync, send) agrees:

* A message is visible to the caller iff a ``bot_messages`` row exists for
  ``(chat_id, message_id)`` whose ``bot_id`` is in the caller's allowed set, optionally
  narrowed by the ``bots`` query parameter. It is an ``EXISTS`` sub-query: a JOIN would
  duplicate rows seen by several bots, and ``SELECT DISTINCT`` over message rows fails on
  PostgreSQL (the ``other_data`` column is ``json``, which has no equality operator).
* Thread scopes: forum chats use the *effective topic* of a message, other chats use the
  reply thread rooted at a message.
"""

from dataclasses import dataclass
from typing import Any, Optional, Set, Type

from fastapi import HTTPException
from sqlalchemy import (
    ColumnElement,
    Integer,
    Select,
    and_,
    case,
    exists,
    func,
    literal_column,
    or_,
    select,
    true,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute, aliased

from app.core.enums import UserRole
from app.db.models.telegram.bot import Bot
from app.db.models.telegram.bot_message import BotMessage
from app.db.models.telegram.message import TelegramMessage
from app.db.models.user_bot import UserBot
from app.schemas.auth import AuthorizedUser

GENERAL_TOPIC_ID = 1

BotIdColumn = InstrumentedAttribute[int] | ColumnElement[int]


@dataclass(frozen=True)
class Access:
    """What the caller may see: ``requested`` is the validated ``bots`` filter (or None)."""

    user_id: int
    is_admin: bool
    requested: Optional[frozenset[int]] = None

    def without_bot_filter(self) -> "Access":
        return Access(self.user_id, self.is_admin, None)


def is_admin_role(role: UserRole) -> bool:
    return role in (UserRole.ADMIN, UserRole.GOD)


def parse_bot_param(bots: Optional[str]) -> Optional[Set[int]]:
    """``bots=1,2`` -> ``{1, 2}``; omitted or empty -> None (every allowed bot)."""
    if not bots:
        return None

    try:
        parsed = {int(x.strip()) for x in bots.split(",") if x.strip()}
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail="Invalid bot parameter; must be comma-separated integers",
        )

    return parsed or None


async def check_bot_access(
    db: AsyncSession,
    user_id: int,
    requested_bot_ids: Optional[Set[int]],
    is_admin: bool,
) -> None:
    """403 unless every requested bot is linked to the user (admin/god: always allowed)."""
    if not requested_bot_ids or is_admin:
        return

    owned_count = (
        await db.execute(
            select(func.count(UserBot.bot_id.distinct())).where(
                UserBot.user_id == user_id,
                UserBot.bot_id.in_(requested_bot_ids),
            )
        )
    ).scalar_one()
    if owned_count != len(requested_bot_ids):
        raise HTTPException(
            status_code=403,
            detail="Forbidden: you don't have access to one or more requested bots",
        )


async def build_access(
    db: AsyncSession, user: AuthorizedUser, bots: Optional[str] = None
) -> Access:
    """Parse and validate the ``bots`` parameter (400 / 403) into an :class:`Access`."""
    requested = parse_bot_param(bots)
    is_admin = is_admin_role(user.role)
    await check_bot_access(db, user.id, requested, is_admin)

    return Access(user.id, is_admin, frozenset(requested) if requested else None)


def allowed_bot_ids(access: Access) -> Select[Any]:
    """SELECT of every bot id the caller may use, ignoring the ``bots`` filter."""
    if access.is_admin:
        return select(Bot.id)

    return select(UserBot.bot_id).where(UserBot.user_id == access.user_id)


def bot_condition(access: Access, bot_id: BotIdColumn) -> ColumnElement[bool]:
    """``bot_id`` is one of the bots the caller may see (and asked for)."""
    allowed: ColumnElement[bool] = true()
    if not access.is_admin:
        allowed = bot_id.in_(allowed_bot_ids(access))

    if access.requested is not None:
        return and_(bot_id.in_(access.requested), allowed)

    return allowed


def visible_exists(
    access: Access,
    chat_id: BotIdColumn,
    message_id: BotIdColumn,
) -> ColumnElement[bool]:
    """``EXISTS`` form of "the caller may see message ``(chat_id, message_id)``"."""
    bm = aliased(BotMessage)

    return (
        exists()
        .where(
            bm.chat_id == chat_id,
            bm.message_id == message_id,
            bot_condition(access, bm.bot_id),
        )
        .correlate_except(bm)
    )


def visible_message(
    access: Access, tm: Type[TelegramMessage] | Any = TelegramMessage
) -> ColumnElement[bool]:
    """:func:`visible_exists` for the (possibly aliased) message entity ``tm``."""
    return visible_exists(access, tm.chat_id, tm.id)


def chat_has_visible_message(
    access: Access, chat_id: BotIdColumn
) -> ColumnElement[bool]:
    """The chat has at least one visible message.

    Equivalent to an EXISTS over visible messages (``bot_messages`` rows are tied to their
    message by a foreign key) but needs no look-up in ``telegram_messages``.
    """
    bm = aliased(BotMessage)

    return (
        exists()
        .where(bm.chat_id == chat_id, bot_condition(access, bm.bot_id))
        .correlate_except(bm)
    )


def not_from_own_bots(
    access: Access, tm: Type[TelegramMessage] | Any = TelegramMessage
) -> ColumnElement[bool]:
    """Message was not sent by one of the caller's own bots (incoming, unread-able)."""
    return or_(
        tm.from_user_id.is_(None), tm.from_user_id.not_in(allowed_bot_ids(access))
    )


def effective_topic(
    tm: Type[TelegramMessage] | Any = TelegramMessage,
) -> ColumnElement[int]:
    """Topic a message of a forum chat belongs to (contract section 2).

    ``CASE WHEN is_topic_message THEN COALESCE(message_thread_id, 1) ELSE 1 END``. The
    literals are inlined so ``GROUP BY`` this expression is valid on PostgreSQL.
    """
    one = literal_column("1", Integer)

    return case(
        (tm.is_topic_message.is_(True), func.coalesce(tm.message_thread_id, one)),
        else_=one,
    )


def thread_scope(
    is_forum: bool,
    thread_id: int,
    tm: Type[TelegramMessage] | Any = TelegramMessage,
) -> ColumnElement[bool]:
    """Messages selected by ``message_thread_id=thread_id`` (contract section 2).

    Forum chats: ``effective_topic(tm) = thread_id``, written in an equivalent form that
    can use the ``(chat_id, message_thread_id, id)`` index. Other chats: the reply thread
    rooted at ``thread_id`` (``message_thread_id = T OR id = T``, root included).
    """
    if is_forum:
        if thread_id == GENERAL_TOPIC_ID:
            return or_(
                tm.is_topic_message.is_(False),
                tm.message_thread_id.is_(None),
                tm.message_thread_id == GENERAL_TOPIC_ID,
            )

        return and_(tm.is_topic_message.is_(True), tm.message_thread_id == thread_id)

    return or_(tm.message_thread_id == thread_id, tm.id == thread_id)
