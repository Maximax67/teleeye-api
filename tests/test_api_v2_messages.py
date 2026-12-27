"""Messages endpoint of API contract v2: paging windows, visibility, thread scopes."""

import asyncio
from typing import Any, Dict, Optional

from telegram import Message

from app.core.enums import UserBotRole, UserRole
from tests.api_env import Env, ids, message

BOT_A, BOT_B, BOT_C = 101, 202, 303
GROUP = -1001
FOREST = -1002  # a forum


async def _scenario(db_url: str) -> None:
    async with Env(db_url) as env:
        await env.add_user("admin", UserRole.ADMIN)
        await env.add_user("alice")
        await env.add_user("bob")
        await env.add_bots(
            BOT_A,
            BOT_B,
            BOT_C,
            links={
                "alice": {BOT_A: UserBotRole.OWNER},
                "bob": {BOT_B: UserBotRole.OWNER},
            },
        )

        # Plain supergroup: ids 1..30 seen by bot A, 20..30 also by bot B. 10/12/14 form a
        # reply thread rooted at message 9.
        for mid in range(1, 31):
            extra: Dict[str, Any] = {}
            if mid in (10, 12, 14):
                extra["message_thread_id"] = 9
            await env.ingest(BOT_A, message(GROUP, mid, f"m{mid}", **extra))
        for mid in range(20, 31):
            await env.ingest(BOT_B, message(GROUP, mid, f"m{mid}"))
        # The same ids exist in another chat: they must not leak into GROUP.
        for mid in range(1, 40):
            await env.ingest(BOT_C, message(-5555, mid, f"other{mid}"))

        env.login("alice")
        base = f"/chats/{GROUP}/messages"

        # --- the four window modes, with exact has_more flags -----------------------------
        status, page = await env.get(base, limit=10)
        assert status == 200
        assert ids(page) == list(range(21, 31))
        assert (page["has_more_older"], page["has_more_newer"]) == (True, False)
        assert all(
            item["bot_ids"] == [BOT_A] for item in page["items"]
        )  # bob's bot hidden

        _, page = await env.get(base, limit=10, before_id=21)
        assert ids(page) == list(range(11, 21))
        assert (page["has_more_older"], page["has_more_newer"]) == (True, True)

        _, page = await env.get(base, limit=10, before_id=5)
        assert ids(page) == [1, 2, 3, 4]
        assert (page["has_more_older"], page["has_more_newer"]) == (False, True)

        _, page = await env.get(base, limit=10, after_id=25)
        assert ids(page) == [26, 27, 28, 29, 30]
        assert (page["has_more_older"], page["has_more_newer"]) == (True, False)

        _, page = await env.get(base, limit=10, after_id=0)
        assert ids(page) == list(range(1, 11))
        assert (page["has_more_older"], page["has_more_newer"]) == (False, True)

        _, page = await env.get(base, limit=10, around_id=15)
        assert ids(page) == list(range(11, 21))
        assert (page["has_more_older"], page["has_more_newer"]) == (True, True)

        _, page = await env.get(base, limit=10, around_id=999)  # missing id: neighbours
        assert ids(page) == list(range(26, 31))
        assert (page["has_more_older"], page["has_more_newer"]) == (True, False)

        _, page = await env.get(base, limit=10, around_id=3)
        assert ids(page) == list(range(1, 9))
        assert (page["has_more_older"], page["has_more_newer"]) == (False, True)

        _, page = await env.get(base, limit=1, around_id=15)  # tiny window still exact
        assert ids(page) == [16]
        assert (page["has_more_older"], page["has_more_newer"]) == (True, True)

        _, page = await env.get(base, limit=200)  # everything, no flags
        assert ids(page) == list(range(1, 31))
        assert (page["has_more_older"], page["has_more_newer"]) == (False, False)

        status, _ = await env.get(base, before_id=5, after_id=3)
        assert status == 400

        # --- visibility ---------------------------------------------------------------------
        status, _ = await env.get(base, bots=BOT_B)  # alice is not linked to bot B
        assert status == 403
        status, _ = await env.get(base, bots="x")
        assert status == 400
        status, _ = await env.get("/chats/-5555/messages")  # only bot C saw it
        assert status == 404
        status, _ = await env.get("/chats/-9999/messages")
        assert status == 404

        env.login("bob")
        _, page = await env.get(base, limit=200)
        assert ids(page) == list(range(20, 31))
        assert all(item["bot_ids"] == [BOT_B] for item in page["items"])

        env.login("admin")
        _, page = await env.get(base, limit=200)
        assert ids(page) == list(range(1, 31))
        by_id = {item["message_id"]: item["bot_ids"] for item in page["items"]}
        assert by_id[5] == [BOT_A] and by_id[25] == [BOT_A, BOT_B]
        _, page = await env.get(base, limit=200, bots=BOT_B)
        assert ids(page) == list(range(20, 31))

        # --- single message ---------------------------------------------------------------
        status, one = await env.get(f"{base}/25")
        assert (
            status == 200 and one["text"] == "m25" and one["bot_ids"] == [BOT_A, BOT_B]
        )
        status, _ = await env.get(f"{base}/5", bots=BOT_B)
        assert status == 404
        status, _ = await env.get(f"{base}/500")
        assert status == 404

        # --- reply thread of a non-forum chat: the root is part of the thread ------------
        env.login("alice")
        _, page = await env.get(base, message_thread_id=9)
        assert ids(page) == [9, 10, 12, 14]
        _, page = await env.get(base, message_thread_id=9, limit=2)
        assert ids(page) == [12, 14] and page["has_more_older"] is True
        _, page = await env.get(
            base, message_thread_id=777
        )  # empty scope: 200, not 404
        assert page == {"items": [], "has_more_older": False, "has_more_newer": False}


async def _forum_scenario(db_url: str) -> None:
    async with Env(db_url) as env:
        await env.add_user("alice")
        await env.add_bots(BOT_A, links={"alice": {BOT_A: UserBotRole.OWNER}})

        def forum(mid: int, text: Optional[str] = None, **kw: Any) -> Message:
            return message(FOREST, mid, text, forum=True, **kw)

        creation = {"forum_topic_created": {"name": "Alpha", "icon_color": 7322096}}
        await env.ingest(
            BOT_A,
            forum(1, "general one"),
            forum(2, "general two"),
            forum(3, None, thread=3, topic=True, **creation),
            forum(
                4, "reply in general", thread=2
            ),  # non-topic reply: thread = replied id
            forum(5, "alpha one", thread=3, topic=True),
            forum(6, "alpha two", thread=3, topic=True),
            forum(7, "beta one", thread=7, topic=True),
        )

        env.login("alice")
        base = f"/chats/{FOREST}/messages"

        _, page = await env.get(base, message_thread_id=3)
        assert ids(page) == [3, 5, 6]

        _, page = await env.get(base, message_thread_id=7)
        assert ids(page) == [7]

        # General (1) = no thread at all + non-topic replies, and nothing from the topics.
        _, page = await env.get(base, message_thread_id=1)
        assert ids(page) == [1, 2, 4]

        _, page = await env.get(base)
        assert ids(page) == [1, 2, 3, 4, 5, 6, 7]


def test_messages_paging_and_visibility(db_url: str) -> None:
    asyncio.run(_scenario(db_url))


def test_forum_topic_scopes(db_url: str) -> None:
    asyncio.run(_forum_scenario(db_url))
