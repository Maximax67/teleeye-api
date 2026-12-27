"""Forum topics and reply threads (API contract v2, sections 2 and 4.8).

Everything is computed with SQL aggregates (``GROUP BY`` the effective topic) plus a handful of
single-message look-ups; no endpoint loads every message of a chat.
"""

from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.enums import MessageType
from app.db.models.telegram.message import TelegramMessage
from app.services.telegram.access import (
    GENERAL_TOPIC_ID,
    Access,
    effective_topic,
    visible_message,
)
from app.services.telegram.chats import get_message_options, serialize_message
from app.services.telegram.read_state import (
    Pointers,
    Unread,
    load_pointers,
    newest_visible_id,
    unread_counts,
)

TOPIC_SERVICE_KEYS = (
    "forum_topic_created",
    "forum_topic_edited",
    "forum_topic_closed",
    "forum_topic_reopened",
    "general_forum_topic_hidden",
    "general_forum_topic_unhidden",
)


@dataclass
class TopicMeta:
    """What the service messages of a forum chat say about one topic."""

    created_name: Optional[str] = None
    edited_name: Optional[str] = None
    reply_name: Optional[str] = None
    icon_color: Optional[int] = None
    icon_custom_emoji_id: Optional[str] = None
    is_closed: bool = False
    is_hidden: bool = False

    @property
    def name(self) -> Optional[str]:
        return self.edited_name or self.created_name or self.reply_name

    @property
    def name_source(self) -> Optional[str]:
        if self.edited_name:
            return "edited"
        if self.created_name:
            return "created"
        if self.reply_name:
            return "reply"

        return None


def _as_dict(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _first_str(value: Any) -> Optional[str]:
    return value if isinstance(value, str) and value else None


def embedded_topic(data: Dict[str, Any]) -> Dict[str, Any]:
    """``reply_to_message.forum_topic_created`` of a message (the pseudo reply), if any."""
    return _as_dict(_as_dict(data.get("reply_to_message")).get("forum_topic_created"))


async def load_topic_meta(
    db: AsyncSession, access: Access, chat_id: int
) -> Dict[int, TopicMeta]:
    """Names, icons and open/closed/hidden state taken from the topic service messages."""
    tm = TelegramMessage
    rows = await db.execute(
        select(tm.id, tm.message_thread_id, tm.other_data)
        .where(
            tm.chat_id == chat_id,
            tm.message_type == MessageType.SERVICE,
            visible_message(access, tm),
            or_(
                *[
                    tm.other_data[key].as_string().is_not(None)
                    for key in TOPIC_SERVICE_KEYS
                ]
            ),
        )
        .order_by(tm.id)
    )

    meta: Dict[int, TopicMeta] = {}

    def of(topic_id: int) -> TopicMeta:
        return meta.setdefault(topic_id, TopicMeta())

    for message_id, thread_id, other_data in rows.all():
        data = _as_dict(other_data)
        topic_id = int(thread_id) if thread_id else GENERAL_TOPIC_ID

        created = data.get("forum_topic_created")
        if created is not None:
            # The creation message *is* the topic: its id is the topic id.
            item = of(int(message_id))
            body = _as_dict(created)
            item.created_name = _first_str(body.get("name")) or item.created_name
            if isinstance(body.get("icon_color"), int):
                item.icon_color = body["icon_color"]
            item.icon_custom_emoji_id = (
                _first_str(body.get("icon_custom_emoji_id"))
                or item.icon_custom_emoji_id
            )

        edited = data.get("forum_topic_edited")
        if edited is not None:
            item = of(topic_id)
            body = _as_dict(edited)
            item.edited_name = _first_str(body.get("name")) or item.edited_name
            if "icon_custom_emoji_id" in body:
                # An empty string removes the custom emoji icon.
                item.icon_custom_emoji_id = _first_str(body.get("icon_custom_emoji_id"))

        if data.get("forum_topic_closed") is not None:
            of(topic_id).is_closed = True
        if data.get("forum_topic_reopened") is not None:
            of(topic_id).is_closed = False
        if data.get("general_forum_topic_hidden") is not None:
            of(GENERAL_TOPIC_ID).is_hidden = True
        if data.get("general_forum_topic_unhidden") is not None:
            of(GENERAL_TOPIC_ID).is_hidden = False

    return meta


def _apply_embedded(meta: TopicMeta, message: TelegramMessage) -> None:
    topic = embedded_topic(_as_dict(message.other_data))
    if not topic:
        return

    meta.reply_name = meta.reply_name or _first_str(topic.get("name"))
    if meta.icon_color is None and isinstance(topic.get("icon_color"), int):
        meta.icon_color = topic["icon_color"]
    meta.icon_custom_emoji_id = meta.icon_custom_emoji_id or _first_str(
        topic.get("icon_custom_emoji_id")
    )


async def _messages_by_id(
    db: AsyncSession, chat_id: int, ids: List[int]
) -> Dict[int, TelegramMessage]:
    if not ids:
        return {}

    tm = TelegramMessage
    result = await db.execute(
        select(tm)
        .where(tm.chat_id == chat_id, tm.id.in_(ids))
        .options(*get_message_options())
    )

    return {m.id: m for m in result.scalars().unique().all()}


def _unread_of(unread: Unread, chat_id: int, thread_id: int) -> int:
    return unread.get(chat_id, {}).get(thread_id, 0)


async def list_forum_topics(
    db: AsyncSession,
    access: Access,
    chat_id: int,
    pointers: Pointers,
    unread: Unread,
) -> List[Dict[str, Any]]:
    tm = TelegramMessage
    topic = effective_topic(tm)
    rows = (
        await db.execute(
            select(
                topic.label("topic_id"),
                func.min(tm.id),
                func.max(tm.id),
                func.count(),
            )
            .where(tm.chat_id == chat_id, visible_message(access, tm))
            .group_by(topic)
        )
    ).all()

    stats = {int(r[0]): (int(r[1]), int(r[2]), int(r[3])) for r in rows}
    stats.setdefault(GENERAL_TOPIC_ID, (0, 0, 0))

    meta = await load_topic_meta(db, access, chat_id)
    lookup_ids = {last for _, last, _ in stats.values() if last}
    nameless = [t for t in stats if t not in meta or not meta[t].name]
    lookup_ids |= {stats[t][0] for t in nameless if stats[t][0]}
    messages = await _messages_by_id(db, chat_id, sorted(lookup_ids))

    items: List[Dict[str, Any]] = []
    for topic_id, (first_id, last_id, count) in stats.items():
        item = meta.setdefault(topic_id, TopicMeta())
        if not item.name:
            # The pseudo reply every plain message of a topic carries (first or newest one).
            for candidate in (messages.get(last_id), messages.get(first_id)):
                if candidate is not None:
                    _apply_embedded(item, candidate)

        last_message = messages.get(last_id)
        items.append(
            {
                "thread_id": topic_id,
                "kind": "topic",
                "is_general": topic_id == GENERAL_TOPIC_ID,
                "name": item.name,
                "name_source": item.name_source,
                "icon_color": item.icon_color,
                "icon_custom_emoji_id": item.icon_custom_emoji_id,
                "is_closed": item.is_closed,
                "is_hidden": item.is_hidden,
                "last_message": serialize_message(last_message)
                if last_message
                else None,
                "root_message": None,
                "message_count": count,
                "unread_count": _unread_of(unread, chat_id, topic_id),
            }
        )

    return items


async def list_reply_threads(
    db: AsyncSession, access: Access, chat_id: int
) -> List[Dict[str, Any]]:
    tm = TelegramMessage
    rows = (
        await db.execute(
            select(tm.message_thread_id, func.max(tm.id), func.count())
            .where(
                tm.chat_id == chat_id,
                visible_message(access, tm),
                tm.message_thread_id.is_not(None),
                tm.id != tm.message_thread_id,
            )
            .group_by(tm.message_thread_id)
        )
    ).all()

    stats = {int(r[0]): (int(r[1]), int(r[2])) for r in rows}
    ids = sorted({last for last, _ in stats.values()} | set(stats))
    messages = await _messages_by_id(db, chat_id, ids)

    visible_ids = set()
    if stats:
        visible_ids = set(
            (
                await db.execute(
                    select(tm.id).where(
                        tm.chat_id == chat_id,
                        tm.id.in_(list(stats)),
                        visible_message(access, tm),
                    )
                )
            )
            .scalars()
            .all()
        )

    items: List[Dict[str, Any]] = []
    for thread_id, (last_id, count) in stats.items():
        last_message = messages.get(last_id)
        root = messages.get(thread_id) if thread_id in visible_ids else None
        items.append(
            {
                "thread_id": thread_id,
                "kind": "reply",
                "is_general": False,
                "name": None,
                "name_source": None,
                "icon_color": None,
                "icon_custom_emoji_id": None,
                "is_closed": False,
                "is_hidden": False,
                "last_message": serialize_message(last_message)
                if last_message
                else None,
                "root_message": serialize_message(root) if root else None,
                "message_count": count,
                "unread_count": 0,
            }
        )

    return items


def _sort_key(item: Dict[str, Any]) -> float:
    last = item["last_message"]
    return float(last["date"]) if last else 0.0


async def list_threads(
    db: AsyncSession, access: Access, chat_id: int, is_forum: bool
) -> Dict[str, Any]:
    """``ThreadsResponse``: topics (forum chats) or reply-thread roots (other chats)."""
    if not is_forum:
        items = await list_reply_threads(db, access, chat_id)
    else:
        pointers = await load_pointers(db, access.user_id, [chat_id])
        last_id = await newest_visible_id(db, access, chat_id)
        unread: Unread = {}
        if last_id is not None and pointers.get(chat_id):
            unread = await unread_counts(
                db, access, [(chat_id, True, last_id)], pointers
            )

        items = await list_forum_topics(db, access, chat_id, pointers, unread)

    items.sort(key=_sort_key, reverse=True)

    return {"is_forum": is_forum, "items": items}
