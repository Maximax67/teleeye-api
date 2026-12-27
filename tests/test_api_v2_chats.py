"""Chat list, sync, read state, threads and sending of API contract v2."""

import asyncio
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import pytest
from sqlalchemy import update
from telegram import Message
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter

from app.core.enums import UserBotRole, UserRole
from app.core.settings import settings
from app.db.models.telegram.message import TelegramMessage
from app.services.telegram import sending
from app.services.telegram.entity_logger import update_message
from app.services.telegram.threads import TopicMeta, _apply_embedded
from tests.api_env import BASE_DATE, Env, ids, message

BOT_A, BOT_B, BOT_C = 101, 202, 303
GROUP = -1001
FOREST = -1002


# --- read state -----------------------------------------------------------------------------


async def _read_state(db_url: str) -> None:
    async with Env(db_url) as env:
        await env.add_user("alice")
        await env.add_user("bob")
        await env.add_bots(
            BOT_A,
            BOT_B,
            links={
                "alice": {BOT_A: UserBotRole.OWNER},
                "bob": {BOT_A: UserBotRole.VIEWER},
            },
        )

        # Non-forum chat: 29 and 30 are written by alice's own bot (never unread for her).
        for mid in range(1, 31):
            own = mid >= 29
            await env.ingest(
                BOT_A,
                message(
                    GROUP,
                    mid,
                    f"m{mid}",
                    sender=BOT_A if own else 42,
                    sender_is_bot=own,
                ),
            )

        env.login("alice")
        _, chat = await env.get(f"/chats/{GROUP}")
        assert (chat["unread_count"], chat["read_messages"]) == (0, [])  # never opened

        read = f"/chats/{GROUP}/messages/read"
        status, body = await env.put(read, {"message_id": 20})
        assert status == 200
        assert body == {
            "message_thread_id": 1,
            "message_id": 20,
            "thread_unread_count": 8,  # 21..28; 29 and 30 are her bot's
            "chat_unread_count": 8,
        }

        _, body = await env.put(read, {"message_id": 10})  # monotonic: stays at 20
        assert body["message_id"] == 20 and body["chat_unread_count"] == 8

        _, chat = await env.get(f"/chats/{GROUP}")
        assert chat["unread_count"] == 8
        assert chat["read_messages"] == [{"message_thread_id": 1, "message_id": 20}]

        _, body = await env.put(
            read, {"message_id": 9999}
        )  # beyond the newest: clamped
        assert body["message_id"] == 30 and body["chat_unread_count"] == 0

        # Another user has a pointer of her own.
        env.login("bob")
        _, chat = await env.get(f"/chats/{GROUP}")
        assert (chat["unread_count"], chat["read_messages"]) == (0, [])
        _, body = await env.put(read, {"message_id": 25})
        # 26, 27, 28: messages of a bot linked to him (even as viewer) are "his" too.
        assert body["chat_unread_count"] == 3

        env.login("alice")
        assert await env.delete(read) == 204
        _, chat = await env.get(f"/chats/{GROUP}")
        assert (chat["unread_count"], chat["read_messages"]) == (0, [])
        status, _ = await env.put("/chats/-424242/messages/read", {})
        assert status == 404

        # No message_id: the newest visible message of the scope.
        _, body = await env.put(read, {})
        assert body["message_id"] == 30

        # --- forum: one pointer per topic, chat total = sum over topics ---------------------
        def forum(mid: int, text_: Optional[str] = None, **kw: Any) -> Message:
            return message(FOREST, mid, text_, forum=True, **kw)

        topic = {"forum_topic_created": {"name": "T", "icon_color": 1}}
        await env.ingest(
            BOT_A,
            forum(1, "g1"),
            forum(2, "g2"),
            forum(3, None, thread=3, topic=True, **topic),
            forum(4, "g reply", thread=2),
            *[forum(mid, f"t3-{mid}", thread=3, topic=True) for mid in (5, 6, 7, 8)],
            forum(9, None, thread=9, topic=True, **topic),
            forum(10, "t9-10", thread=9, topic=True),
            forum(11, "t9-11", thread=9, topic=True),
        )
        read = f"/chats/{FOREST}/messages/read"

        _, body = await env.put(read, {"message_thread_id": 3, "message_id": 5})
        assert body == {
            "message_thread_id": 3,
            "message_id": 5,
            "thread_unread_count": 3,  # 6, 7, 8
            "chat_unread_count": 3,
        }
        _, body = await env.put(read, {"message_thread_id": 9})  # newest of topic 9
        assert (body["message_id"], body["thread_unread_count"]) == (11, 0)
        _, body = await env.put(read, {"message_thread_id": 1, "message_id": 1})
        assert body["thread_unread_count"] == 2  # 2 and the non-topic reply 4
        assert body["chat_unread_count"] == 5

        _, body = await env.put(read, {"message_thread_id": 3, "message_id": 100})
        assert body["message_id"] == 8  # clamped to the newest message OF THE TOPIC
        _, body = await env.put(
            read, {"message_thread_id": 55}
        )  # empty topic: no pointer
        assert body["message_id"] == 0

        _, chat = await env.get(f"/chats/{FOREST}")
        assert chat["unread_count"] == 2  # topic 3 is read up to 8 now; General has 2
        assert chat["read_messages"] == [
            {"message_thread_id": 1, "message_id": 1},
            {"message_thread_id": 3, "message_id": 8},
            {"message_thread_id": 9, "message_id": 11},
        ]
        _, threads = await env.get(f"/chats/{FOREST}/threads")
        assert {t["thread_id"]: t["unread_count"] for t in threads["items"]} == {
            1: 2,
            3: 0,
            9: 0,
        }

        assert await env.delete(read, message_thread_id=3) == 204
        _, chat = await env.get(f"/chats/{FOREST}")
        assert [r["message_thread_id"] for r in chat["read_messages"]] == [1, 9]


# --- threads --------------------------------------------------------------------------------


async def _threads(db_url: str) -> None:
    async with Env(db_url) as env:
        await env.add_user("alice")
        await env.add_bots(BOT_A, links={"alice": {BOT_A: UserBotRole.OWNER}})

        def forum(mid: int, text_: Optional[str] = None, **kw: Any) -> Message:
            return message(FOREST, mid, text_, forum=True, **kw)

        def service(mid: int, thread: Optional[int], **body: Any) -> Message:
            return forum(mid, None, thread=thread, topic=thread is not None, **body)

        await env.ingest(
            BOT_A,
            forum(1, "general"),
            service(3, 3, forum_topic_created={"name": "Alpha", "icon_color": 7322096}),
            forum(5, "alpha", thread=3, topic=True),
            forum(6, "alpha 2", thread=3, topic=True),
            service(
                7,
                7,
                forum_topic_created={
                    "name": "Beta",
                    "icon_color": 1,
                    "icon_custom_emoji_id": "5",
                },
            ),
            forum(8, "beta", thread=7, topic=True),
            service(
                12, 7, forum_topic_edited={"name": "Beta 2", "icon_custom_emoji_id": ""}
            ),
            service(13, 3, forum_topic_closed={}),
            service(15, 7, forum_topic_closed={}),
            service(16, 7, forum_topic_reopened={}),
            # Topic 9: its creation message was never logged, but every message of the
            # topic carries the pseudo reply to it.
            forum(
                20,
                "gamma",
                thread=9,
                topic=True,
                reply_to_message={
                    "message_id": 9,
                    "date": BASE_DATE + 9,
                    "chat": {
                        "id": FOREST,
                        "type": "supergroup",
                        "title": "x",
                        "is_forum": True,
                    },
                    "message_thread_id": 9,
                    "is_topic_message": True,
                    "forum_topic_created": {"name": "Gamma", "icon_color": 42},
                },
            ),
            forum(21, "no name topic", thread=30, topic=True),
        )

        env.login("alice")
        status, threads = await env.get(f"/chats/{FOREST}/threads")
        assert status == 200 and threads["is_forum"] is True

        by_id: Dict[int, Dict[str, Any]] = {t["thread_id"]: t for t in threads["items"]}
        assert set(by_id) == {1, 3, 7, 9, 30}
        assert all(t["kind"] == "topic" for t in by_id.values())

        assert (by_id[3]["name"], by_id[3]["name_source"]) == ("Alpha", "created")
        assert by_id[3]["icon_color"] == 7322096 and by_id[3]["is_closed"] is True
        assert by_id[3]["message_count"] == 4  # creation, two messages, "closed"
        assert by_id[3]["last_message"]["message_id"] == 13

        assert (by_id[7]["name"], by_id[7]["name_source"]) == ("Beta 2", "edited")
        assert by_id[7]["is_closed"] is False  # closed then reopened
        assert by_id[7]["icon_custom_emoji_id"] is None  # "" removes the icon

        assert by_id[9]["name"] == "Gamma"  # from the pseudo reply (or its logged copy)
        assert by_id[9]["name_source"] in ("reply", "created")
        assert by_id[30]["name"] is None and by_id[30]["name_source"] is None

        assert by_id[1]["is_general"] is True and by_id[1]["name"] is None
        assert by_id[1]["last_message"]["message_id"] == 1
        # newest topic first
        assert [t["thread_id"] for t in threads["items"]] == [30, 9, 7, 3, 1]

        # General is listed even when it has no messages at all.
        await env.ingest(BOT_A, forum(22, "only topic", thread=3, topic=True))
        async with Env(db_url) as other:
            await other.add_user("alice")
            await other.add_bots(BOT_A, links={"alice": {BOT_A: UserBotRole.OWNER}})
            await other.ingest(
                BOT_A, message(FOREST, 5, "x", forum=True, thread=3, topic=True)
            )
            other.login("alice")
            _, threads = await other.get(f"/chats/{FOREST}/threads")
            general = [t for t in threads["items"] if t["thread_id"] == 1][0]
            assert general["last_message"] is None and general["message_count"] == 0

    # --- non-forum chat: reply threads rooted at a message --------------------------------
    async with Env(db_url) as env:
        await env.add_user("alice")
        await env.add_bots(BOT_A, links={"alice": {BOT_A: UserBotRole.OWNER}})
        for mid in range(1, 11):
            await env.ingest(BOT_A, message(GROUP, mid, f"m{mid}"))
        await env.ingest(
            BOT_A,
            message(GROUP, 11, "r1", thread=5),
            message(GROUP, 12, "r2", thread=5),
            message(GROUP, 13, "r3", thread=2),
            message(GROUP, 14, "orphan reply", thread=99),
        )

        env.login("alice")
        _, threads = await env.get(f"/chats/{GROUP}/threads")
        assert threads["is_forum"] is False
        items = threads["items"]
        assert [t["thread_id"] for t in items] == [99, 2, 5]  # newest reply first
        assert all(t["kind"] == "reply" and t["unread_count"] == 0 for t in items)
        five = [t for t in items if t["thread_id"] == 5][0]
        assert five["message_count"] == 2 and five["last_message"]["message_id"] == 12
        assert five["root_message"]["message_id"] == 5
        assert [t for t in items if t["thread_id"] == 99][0]["root_message"] is None

        _, page = await env.get(f"/chats/{GROUP}/messages", message_thread_id=5)
        assert ids(page) == [5, 11, 12]


def test_embedded_topic_name_fallback() -> None:
    """The pseudo reply names a topic whose creation message is unknown."""
    row = TelegramMessage(
        id=5,
        chat_id=FOREST,
        other_data={
            "reply_to_message": {
                "message_id": 9,
                "forum_topic_created": {"name": "Gamma", "icon_color": 42},
            }
        },
    )
    meta = TopicMeta()
    _apply_embedded(meta, row)
    assert (meta.name, meta.name_source, meta.icon_color) == ("Gamma", "reply", 42)

    known = TopicMeta(created_name="Real")
    _apply_embedded(known, row)
    assert (known.name, known.name_source) == ("Real", "created")  # created wins


# --- chat list, search and sync -----------------------------------------------------------


async def _chat_list(db_url: str) -> None:
    async with Env(db_url) as env:
        await env.add_user("admin", UserRole.ADMIN)
        await env.add_user("alice")
        await env.add_user("bob")
        await env.add_bots(
            BOT_A,
            BOT_B,
            BOT_C,
            links={
                "alice": {BOT_A: UserBotRole.OWNER, BOT_B: UserBotRole.VIEWER},
                "bob": {BOT_B: UserBotRole.OWNER},
            },
        )
        await env.ingest(
            BOT_A, *[message(GROUP, i, "g", title="Team 100% done") for i in (1, 2, 3)]
        )
        await env.ingest(BOT_B, *[message(-1002, i, "u", title="a_b") for i in (1, 2)])
        await env.ingest(BOT_A, message(-1003, 50, "newest", title="abc"))
        await env.ingest(BOT_B, message(-1003, 50, "newest", title="abc"))
        await env.ingest(BOT_A, message(7, 20, "dm", title="Zed"))
        await env.ingest(BOT_C, message(-1004, 1, "hidden", title="C only"))

        env.login("alice")
        _, page = await env.get("/chats")
        assert [c["id"] for c in page["items"]] == [-1003, 7, GROUP, -1002]
        assert (page["total"], page["page"], page["pages"]) == (4, 1, 1)
        by_id = {c["id"]: c for c in page["items"]}
        assert by_id[-1003]["bot_ids"] == [BOT_A, BOT_B]
        assert (
            by_id[-1003]["send_bot_ids"] == [BOT_A] and by_id[-1003]["can_send"] is True
        )
        assert by_id[-1002]["bot_ids"] == [BOT_B]  # alice only views bot B
        assert by_id[-1002]["send_bot_ids"] == [] and by_id[-1002]["can_send"] is False
        assert by_id[-1003]["last_message"]["message_id"] == 50
        assert by_id[GROUP]["unread_count"] == 0 and by_id[GROUP]["read_messages"] == []

        settings.VIEWERS_CAN_SEND = True
        try:
            _, page = await env.get("/chats")
            assert {c["id"]: c["can_send"] for c in page["items"]}[-1002] is True
        finally:
            settings.VIEWERS_CAN_SEND = False

        _, page = await env.get("/chats", bots=BOT_A)
        assert [c["id"] for c in page["items"]] == [-1003, 7, GROUP]
        assert page["items"][0]["bot_ids"] == [BOT_A]
        status, _ = await env.get("/chats", bots=BOT_C)
        assert status == 403

        _, page = await env.get("/chats", chat_types="private")
        assert [c["id"] for c in page["items"]] == [7]
        _, page = await env.get("/chats", chat_types="private,supergroup,nonsense")
        assert page["total"] == 4
        _, page = await env.get("/chats", size=2, page=2)
        assert (page["total"], page["pages"]) == (4, 2)
        assert [c["id"] for c in page["items"]] == [GROUP, -1002]

        # LIKE wildcards are escaped
        _, page = await env.get("/chats", search="100%")
        assert [c["id"] for c in page["items"]] == [GROUP]
        _, page = await env.get("/chats", search="a_b")
        assert [c["id"] for c in page["items"]] == [-1002]  # not "abc"
        _, page = await env.get("/chats", search="ZED")
        assert [c["id"] for c in page["items"]] == [7]
        _, page = await env.get("/chats", search="nothing like this")
        assert (page["items"], page["total"]) == ([], 0)

        env.login("bob")
        _, page = await env.get("/chats")
        assert [c["id"] for c in page["items"]] == [-1003, -1002]
        assert all(c["send_bot_ids"] == [BOT_B] for c in page["items"])

        env.login("admin")
        _, page = await env.get("/chats")
        assert page["total"] == 5
        assert {c["id"]: c["send_bot_ids"] for c in page["items"]}[-1003] == [
            BOT_A,
            BOT_B,
        ]

        status, _ = await env.get("/chats/-1004", bots=BOT_A)
        assert status == 404  # chat exists, but not for this bot filter
        status, chat = await env.get("/chats/-1004")
        assert status == 200 and chat["bot_ids"] == [BOT_C]

        # --- sync ------------------------------------------------------------------------------
        env.login("alice")
        status, sync = await env.get("/chats/sync")  # no `since`: the newest chats
        assert status == 200 and len(sync["items"]) == 4 and sync["truncated"] is False

        _, sync = await env.get("/chats/sync", since=time.time() - 3600)
        assert len(sync["items"]) == 4
        assert abs(sync["server_time"] - time.time()) < 60

        _, sync = await env.get("/chats/sync", since=time.time() + 3600)
        assert sync["items"] == []

        mark = time.time()
        await asyncio.sleep(0.05)
        await env.ingest(BOT_A, message(GROUP, 4, "fresh", title="Team 100% done"))
        _, sync = await env.get("/chats/sync", since=mark)
        assert [c["id"] for c in sync["items"]] == [GROUP]
        assert sync["items"][0]["last_message"]["message_id"] == 4

        # An edit creates no bot_messages row; it is found through the edit date (set in the
        # future here so that only this branch can match).
        future = int(time.time()) + 1000
        async with await env.session() as db:
            edited = message(-1003, 50, "edited!", title="abc", edit_date=future)
            await update_message(db, edited, BOT_A)
            await db.commit()
        _, sync = await env.get("/chats/sync", since=future - 500)
        assert [c["id"] for c in sync["items"]] == [-1003]
        assert sync["items"][0]["last_message"]["text"] == "edited!"
        async with await env.session() as db:
            await db.execute(
                update(TelegramMessage)
                .where(TelegramMessage.chat_id == -1003)
                .values(edit_date=None)
            )
            await db.commit()

        # Moving the read pointer (from another device) changes the chat for this user only.
        mark = time.time()
        await asyncio.sleep(0.05)
        await env.put(f"/chats/{GROUP}/messages/read", {"message_id": 2})
        _, sync = await env.get("/chats/sync", since=mark)
        assert [c["id"] for c in sync["items"]] == [GROUP]
        assert sync["items"][0]["unread_count"] == 2
        env.login("bob")
        _, sync = await env.get("/chats/sync", since=mark)
        assert sync["items"] == []

        status, _ = await env.get("/chats/sync", since=-1)
        assert status == 422


# --- sending --------------------------------------------------------------------------------


class FakeTelegramBot:
    """Stands in for ``telegram.Bot``: records ``send_message`` calls, can fail on demand."""

    def __init__(self, bot_id: int, world: "World") -> None:
        self.bot_id = bot_id
        self.world = world

    async def send_message(self, **kwargs: Any) -> Message:
        self.world.calls.append((self.bot_id, kwargs))
        outcome = self.world.outcomes.get(self.bot_id)
        if isinstance(outcome, Exception):
            raise outcome

        self.world.next_id += 1
        chat_id = kwargs["chat_id"]
        data: Dict[str, Any] = {
            "message_id": self.world.next_id,
            "date": BASE_DATE + self.world.next_id,
            "chat": {"id": chat_id, "type": "supergroup", "title": f"Chat {chat_id}"},
            "from": {
                "id": self.bot_id,
                "is_bot": True,
                "first_name": f"bot{self.bot_id}",
            },
            "text": kwargs["text"],
        }
        if "message_thread_id" in kwargs:
            data["message_thread_id"] = kwargs["message_thread_id"]
            data["is_topic_message"] = True

        return Message.de_json(data)


class World:
    def __init__(self) -> None:
        self.calls: List[Any] = []
        self.outcomes: Dict[int, Optional[Exception]] = {}
        self.next_id = 1000


async def _send(db_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    world = World()
    monkeypatch.setattr(
        sending,
        "get_telegram_bot_from_encrypted",
        lambda bot_id, token: FakeTelegramBot(bot_id, world),
    )

    async with Env(db_url) as env:
        await env.add_user("admin", UserRole.ADMIN)
        await env.add_user("alice")
        await env.add_user("bob")
        await env.add_user("carol")
        await env.add_bots(
            BOT_A,
            BOT_B,
            BOT_C,
            links={
                "alice": {BOT_A: UserBotRole.OWNER},
                "bob": {BOT_A: UserBotRole.VIEWER, BOT_B: UserBotRole.OWNER},
                "carol": {BOT_A: UserBotRole.VIEWER},
            },
        )
        for mid in (1, 2, 3):
            await env.ingest(BOT_A, message(GROUP, mid, f"m{mid}"))
            await env.ingest(BOT_B, message(GROUP, mid, f"m{mid}"))
        await env.ingest(BOT_A, message(FOREST, 1, "f", forum=True))
        await env.ingest(BOT_C, message(-1004, 1, "c only"))
        # Bot B was active in GROUP more recently than bot A.
        now = datetime.now(timezone.utc)
        await env.set_timestamps(BOT_A, GROUP, now - timedelta(hours=1))
        await env.set_timestamps(BOT_B, GROUP, now)

        url = f"/chats/{GROUP}/messages"

        # An owner sends with her bot; the stored message comes back with bot_ids.
        env.login("alice")
        response = await env.post(url, {"text": "hello", "reply_to_message_id": 2})
        assert response.status_code == 200, response.text
        sent = response.json()
        assert (sent["message_id"], sent["text"], sent["bot_ids"]) == (
            1001,
            "hello",
            [BOT_A],
        )
        assert sent["from"]["id"] == BOT_A and sent["message_type"] == "text"
        ((bot_id, call),) = world.calls
        assert bot_id == BOT_A and call["chat_id"] == GROUP
        assert call["reply_parameters"].message_id == 2
        assert "message_thread_id" not in call and "parse_mode" not in call
        _, page = await env.get(url, limit=1)
        assert ids(page) == [1001]  # it is in the database and visible right away

        # Viewers cannot send; owners of another bot can, with that bot.
        world.calls.clear()
        env.login("carol")
        assert (await env.post(url, {"text": "x"})).status_code == 403
        settings.VIEWERS_CAN_SEND = True
        try:
            assert (await env.post(url, {"text": "x"})).status_code == 200
        finally:
            settings.VIEWERS_CAN_SEND = False
        assert [b for b, _ in world.calls] == [BOT_A]

        world.calls.clear()
        env.login("bob")
        response = await env.post(
            url,
            {"text": "from bob", "parse_mode": "HTML", "disable_link_preview": True},
        )
        assert response.json()["bot_ids"] == [BOT_B]  # his own bot, not the viewed one
        ((_, call),) = world.calls
        assert call["parse_mode"] == "HTML" and call["link_preview_options"].is_disabled

        # Admin: most recently active bot first, then fall back when it cannot write.
        world.calls.clear()
        env.login("admin")
        world.outcomes[BOT_B] = Forbidden(
            "Forbidden: bot was kicked from the supergroup chat"
        )
        response = await env.post(url, {"text": "fallback"})
        assert response.status_code == 200 and response.json()["bot_ids"] == [BOT_A]
        assert [b for b, _ in world.calls] == [BOT_B, BOT_A]

        # Bot A has just sent a message, so it is now the most recently active one.
        world.calls.clear()
        world.outcomes[BOT_A] = Forbidden("Forbidden: bot was blocked by the user")
        response = await env.post(url, {"text": "nobody"})
        assert response.status_code == 403 and "kicked" in response.json()["detail"]
        assert [b for b, _ in world.calls] == [BOT_A, BOT_B]

        # A request error is the caller's problem: no fallback to the next bot.
        world.calls.clear()
        world.outcomes[BOT_A] = BadRequest("Bad Request: message is too long")
        response = await env.post(url, {"text": "x"})
        assert response.status_code == 400 and "too long" in response.json()["detail"]
        assert [b for b, _ in world.calls] == [BOT_A]

        world.outcomes[BOT_A] = RetryAfter(7)
        response = await env.post(url, {"text": "x"})
        assert response.status_code == 429 and response.headers["retry-after"] == "8"

        world.outcomes[BOT_A] = NetworkError("connection reset")
        assert (await env.post(url, {"text": "x"})).status_code == 502
        world.outcomes.clear()

        # Picking a bot explicitly.
        world.calls.clear()
        response = await env.post(url, {"text": "pick", "bot_id": BOT_A})
        assert response.status_code == 200 and [b for b, _ in world.calls] == [BOT_A]
        assert (await env.post(url, {"text": "x", "bot_id": BOT_C})).status_code == 403

        # Topics: the thread id is only forwarded for a forum topic other than General.
        world.calls.clear()
        forum_url = f"/chats/{FOREST}/messages"
        await env.post(forum_url, {"text": "t", "message_thread_id": 3})
        await env.post(forum_url, {"text": "g", "message_thread_id": 1})
        await env.post(
            url, {"text": "n", "message_thread_id": 9}
        )  # not a forum: ignored
        forwarded = [kw.get("message_thread_id") for _, kw in world.calls]
        assert forwarded == [3, None, None]

        # Validation and unknown chats.
        assert (await env.post(url, {"text": ""})).status_code == 422
        assert (await env.post(url, {"text": "   "})).status_code == 422
        assert (await env.post(url, {"text": "x" * 4097})).status_code == 422
        assert (
            await env.post(url, {"text": "x", "parse_mode": "Markdown"})
        ).status_code == 422
        assert (
            await env.post("/chats/-31337/messages", {"text": "x"})
        ).status_code == 404


def test_read_state(db_url: str) -> None:
    asyncio.run(_read_state(db_url))


def test_threads(db_url: str) -> None:
    asyncio.run(_threads(db_url))


def test_chat_list_search_and_sync(db_url: str) -> None:
    asyncio.run(_chat_list(db_url))


def test_send_message(db_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    asyncio.run(_send(db_url, monkeypatch))
