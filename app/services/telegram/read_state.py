"""Read pointers and unread counts (API contract v2, section 3).

* One pointer per ``(user, chat, thread)``. ``thread`` is the *effective topic* for forum
  chats and ``1`` for every other chat (one pointer for the whole chat).
* Unread in a scope = visible messages that are **not from the caller's own bots** with
  ``id > pointer``. A scope without a pointer has no unread count (0): the client shows
  "never opened" from the missing ``read_messages`` entry instead.
* Only ids above ``last_id - UNREAD_WINDOW`` are inspected, so the cost is bounded however
  stale a pointer is; counts are therefore capped at ``UNREAD_CAP``.
"""

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import BigInteger, Select, case, func, literal_column, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.db.models.telegram.bot_message import BotMessage
from app.db.models.telegram.message import TelegramMessage
from app.db.models.telegram.read_messages import ReadMessages
from app.services.telegram.access import (
    GENERAL_TOPIC_ID,
    Access,
    bot_condition,
    effective_topic,
    not_from_own_bots,
    thread_scope,
    visible_message,
)
from app.services.telegram.upsert import dialect_insert

UNREAD_WINDOW = 1000
UNREAD_CAP = 1000
_UNION_CHUNK = 40
_UPSERT_CHUNK = 500

AnySelect = Select[*tuple[Any, ...]]

# chat id -> thread id -> message id of the pointer
Pointers = dict[int, dict[int, int]]
# chat id -> thread id -> unread count
Unread = dict[int, dict[int, int]]


async def load_pointers(
    db: AsyncSession, user_id: int, chat_ids: Sequence[int]
) -> Pointers:
    """Every read pointer of ``user_id`` in the given chats."""
    out: Pointers = {}
    if not chat_ids:
        return out

    rm = ReadMessages
    rows = await db.execute(
        select(rm.chat_id, rm.message_thread_id, rm.message_id).where(
            rm.user_id == user_id, rm.chat_id.in_(list(chat_ids))
        )
    )
    for chat_id, thread_id, message_id in rows.all():
        out.setdefault(int(chat_id), {})[int(thread_id)] = int(message_id)

    return out


def _unread_select(
    access: Access,
    chat_id: int,
    is_forum: bool,
    pointers: Mapping[int, int],
    last_id: int,
) -> AnySelect | None:
    """``(chat_id, thread_id, n)`` rows for one chat, or None when nothing can be unread."""
    if not pointers:
        return None

    tm = TelegramMessage
    floor = max(last_id - UNREAD_WINDOW, 0)
    chat_col = literal_column(str(int(chat_id)), BigInteger).label("chat_id")
    base = [
        tm.chat_id == chat_id,
        visible_message(access, tm),
        not_from_own_bots(access, tm),
    ]

    if is_forum:
        topic = effective_topic(tm)
        # A topic without a pointer compares against last_id: nothing is newer, count 0.
        after = case(
            *[(topic == thread, pointer) for thread, pointer in pointers.items()],
            else_=last_id,
        )
        return (
            select(chat_col, topic.label("thread_id"), func.count().label("n"))
            .where(*base, tm.id > floor, tm.id > after)
            .group_by(topic)
        )

    pointer = pointers.get(GENERAL_TOPIC_ID)
    if pointer is None:
        return None

    return select(
        chat_col,
        literal_column(str(GENERAL_TOPIC_ID), BigInteger).label("thread_id"),
        func.count().label("n"),
    ).where(*base, tm.id > max(pointer, floor))


async def unread_counts(
    db: AsyncSession,
    access: Access,
    chats: Sequence[tuple[int, bool, int]],
    pointers: Pointers,
) -> Unread:
    """Unread per ``(chat, thread)``; ``chats`` holds ``(chat_id, is_forum, last_visible_id)``."""
    selects: list[AnySelect] = []
    for chat_id, is_forum, last_id in chats:
        stmt = _unread_select(
            access, chat_id, is_forum, pointers.get(chat_id, {}), last_id
        )
        if stmt is not None:
            selects.append(stmt)

    out: Unread = {}
    for start in range(0, len(selects), _UNION_CHUNK):
        chunk = selects[start : start + _UNION_CHUNK]
        query = chunk[0] if len(chunk) == 1 else union_all(*chunk)
        for chat_id, thread_id, n in (await db.execute(query)).all():
            out.setdefault(int(chat_id), {})[int(thread_id)] = min(int(n), UNREAD_CAP)

    return out


def chat_total(per_thread: Mapping[int, int]) -> int:
    """Chat-level unread: the sum over topics (a single entry for non-forum chats)."""
    return min(sum(per_thread.values()), UNREAD_CAP)


async def newest_visible_id(
    db: AsyncSession,
    access: Access,
    chat_id: int,
    *,
    forum_thread: int | None = None,
) -> int | None:
    """Highest visible message id of the chat, or of one forum topic."""
    tm = TelegramMessage
    conditions = [tm.chat_id == chat_id, visible_message(access, tm)]
    if forum_thread is not None:
        conditions.append(thread_scope(True, forum_thread, tm))

    result = (
        await db.execute(select(func.max(tm.id)).where(*conditions))
    ).scalar_one_or_none()

    return int(result) if result is not None else None


async def newest_visible_ids(
    db: AsyncSession, access: Access, chat_ids: Sequence[int]
) -> dict[int, int]:
    """Highest visible message id of each chat (chats without one are left out)."""
    if not chat_ids:
        return {}

    bm = aliased(BotMessage)
    rows = await db.execute(
        select(bm.chat_id, func.max(bm.message_id))
        .where(bm.chat_id.in_(list(chat_ids)), bot_condition(access, bm.bot_id))
        .group_by(bm.chat_id)
    )

    return {int(chat_id): int(last_id) for chat_id, last_id in rows.all()}


async def _upsert_pointers(
    db: AsyncSession, user_id: int, targets: Sequence[tuple[int, int, int]]
) -> None:
    """Monotonic upsert of ``(chat_id, thread_id, message_id)`` read pointers."""
    now = datetime.now(UTC)
    for start in range(0, len(targets), _UPSERT_CHUNK):
        stmt = dialect_insert(db)(ReadMessages).values(
            [
                {
                    "user_id": user_id,
                    "chat_id": chat_id,
                    "message_thread_id": thread_id,
                    "message_id": message_id,
                    "created_at": now,
                    "updated_at": now,
                }
                for chat_id, thread_id, message_id in targets[
                    start : start + _UPSERT_CHUNK
                ]
            ]
        )
        await db.execute(
            stmt.on_conflict_do_update(
                index_elements=[
                    ReadMessages.user_id,
                    ReadMessages.chat_id,
                    ReadMessages.message_thread_id,
                ],
                set_={"message_id": stmt.excluded.message_id, "updated_at": now},
                where=ReadMessages.message_id < stmt.excluded.message_id,
            )
        )


async def advance_pointer(
    db: AsyncSession, user_id: int, chat_id: int, thread_id: int, message_id: int
) -> int:
    """Monotonic upsert (the pointer never moves backwards); returns the stored pointer."""
    await _upsert_pointers(db, user_id, [(chat_id, thread_id, message_id)])

    stored = await db.execute(
        select(ReadMessages.message_id).where(
            ReadMessages.user_id == user_id,
            ReadMessages.chat_id == chat_id,
            ReadMessages.message_thread_id == thread_id,
        )
    )

    return int(stored.scalar_one())


async def mark_all_read(
    db: AsyncSession, access: Access, chats: Sequence[tuple[int, bool]]
) -> None:
    """Read everything visible in the given ``(chat_id, is_forum)`` chats.

    A forum gets one pointer per topic, any other chat its single pointer. The caller
    commits.
    """
    targets: list[tuple[int, int, int]] = []

    plain = [chat_id for chat_id, is_forum in chats if not is_forum]
    for chat_id, last_id in (await newest_visible_ids(db, access, plain)).items():
        targets.append((chat_id, GENERAL_TOPIC_ID, last_id))

    forums = [chat_id for chat_id, is_forum in chats if is_forum]
    if forums:
        tm = TelegramMessage
        topic = effective_topic(tm)
        rows = await db.execute(
            select(tm.chat_id, topic, func.max(tm.id))
            .where(tm.chat_id.in_(forums), visible_message(access, tm))
            .group_by(tm.chat_id, topic)
        )
        targets.extend((int(c), int(t), int(m)) for c, t, m in rows.all())

    await _upsert_pointers(db, access.user_id, [t for t in targets if t[2] > 0])
