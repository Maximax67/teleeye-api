"""Pins, archive, folders, unread badges and "mark as read"."""

import asyncio
import time
from typing import Any

import pytest

from app.core.enums import UserBotRole
from app.core.settings import settings
from tests.api_env import Env, message

BOT_A, BOT_B = 101, 202
OLD, MID, NEW = -1001, -1002, -1003  # by last message
FORUM = -1004
PRIVATE_B = 555  # only BOT_B sees it


async def _seed(env: Env) -> None:
    await env.add_user("alice")
    await env.add_user("bob")
    await env.add_bots(
        BOT_A,
        BOT_B,
        links={
            "alice": {BOT_A: UserBotRole.OWNER},
            "bob": {BOT_A: UserBotRole.VIEWER, BOT_B: UserBotRole.OWNER},
        },
    )
    await env.ingest(BOT_A, message(OLD, 1, "old"), message(OLD, 2, "old 2"))
    await env.ingest(BOT_A, message(MID, 11, "mid"))
    await env.ingest(BOT_A, message(NEW, 21, "new"))
    await env.ingest(BOT_B, message(PRIVATE_B, 31, "secret"))


async def _chat_ids(env: Env, **params: Any) -> list[int]:
    status, page = await env.get("/chats", **params)
    assert status == 200, page
    assert page["total"] == len(page["items"])
    return [chat["id"] for chat in page["items"]]


async def _set(env: Env, chat_id: int, **body: Any) -> dict[str, Any]:
    status, chat = await env.patch(f"/chats/{chat_id}/preferences", body)
    assert status == 200, chat
    return dict(chat)


# --- pins and archive -------------------------------------------------------------------------


async def _pins_and_archive(db_url: str) -> None:
    async with Env(db_url) as env:
        await _seed(env)
        env.login("alice")
        assert await _chat_ids(env) == [NEW, MID, OLD]

        chat = await _set(env, OLD, pinned=True)
        assert chat["pinned_at"] is not None and chat["is_archived"] is False
        first_pin = chat["pinned_at"]
        await asyncio.sleep(0.02)
        await _set(env, MID, pinned=True)
        assert await _chat_ids(env) == [MID, OLD, NEW]  # latest pin first
        # pinning a pinned chat changes nothing
        assert (await _set(env, OLD, pinned=True))["pinned_at"] == first_pin
        assert await _chat_ids(env) == [MID, OLD, NEW]

        chat = await _set(env, MID, pinned=False)
        assert chat["pinned_at"] is None
        assert await _chat_ids(env) == [OLD, NEW, MID]

        # archiving unpins, hides from the main list and lists under the archive
        chat = await _set(env, OLD, archived=True)
        assert (chat["is_archived"], chat["pinned_at"]) == (True, None)
        assert await _chat_ids(env, archived="false") == [NEW, MID]
        assert await _chat_ids(env, archived="true") == [OLD]
        assert await _chat_ids(env) == [NEW, MID, OLD]  # no filter: everything

        # a new message does not bring it back
        await env.ingest(BOT_A, message(OLD, 41, "still archived"))
        assert await _chat_ids(env, archived="false") == [NEW, MID]
        _, chat = await env.get(f"/chats/{OLD}")
        assert chat["is_archived"] is True

        chat = await _set(env, OLD, archived=False)
        assert chat["is_archived"] is False
        assert await _chat_ids(env, archived="false") == [OLD, NEW, MID]

        # it is private: bob sees no pin and no archive of alice
        await _set(env, NEW, archived=True)
        env.login("bob")
        _, page = await env.get("/chats")
        assert [(c["id"], c["is_archived"], c["pinned_at"]) for c in page["items"]] == [
            (OLD, False, None),
            (PRIVATE_B, False, None),
            (NEW, False, None),
            (MID, False, None),
        ]

        env.login("alice")
        status, _ = await env.patch(f"/chats/{PRIVATE_B}/preferences", {"pinned": True})
        assert status == 404
        status, _ = await env.patch(f"/chats/{OLD}/preferences", {})
        assert status == 422


def test_pins_and_archive(db_url: str) -> None:
    asyncio.run(_pins_and_archive(db_url))


async def _sync_sees_preferences(db_url: str) -> None:
    async with Env(db_url) as env:
        await _seed(env)
        env.login("alice")
        await asyncio.sleep(0.05)
        since = time.time()
        _, body = await env.get("/chats/sync", since=since)
        assert body["items"] == []

        await _set(env, MID, archived=True)
        _, body = await env.get("/chats/sync", since=since)
        assert [(c["id"], c["is_archived"]) for c in body["items"]] == [(MID, True)]

        since = time.time()
        await asyncio.sleep(0.02)
        await _set(env, MID, archived=False)  # switching off is a change too
        _, body = await env.get("/chats/sync", since=since)
        assert [(c["id"], c["is_archived"]) for c in body["items"]] == [(MID, False)]


def test_sync_sees_preferences(db_url: str) -> None:
    asyncio.run(_sync_sees_preferences(db_url))


# --- mark as read and badges ------------------------------------------------------------------


async def _mark_read(db_url: str) -> None:
    async with Env(db_url) as env:
        await _seed(env)
        await env.ingest(
            BOT_A,
            message(FORUM, 51, "general", forum=True),
            message(FORUM, 52, "topic 7", forum=True, thread=7, topic=True),
            message(FORUM, 53, "topic 9", forum=True, thread=9, topic=True),
        )
        env.login("alice")

        _, summary = await env.get("/chats/summary")
        assert summary == {"unread": [], "archived_count": 0}  # nothing opened yet

        # open two chats at their first message, then more arrives
        for chat_id, message_id in ((OLD, 1), (FORUM, 51)):
            status, _ = await env.put(
                f"/chats/{chat_id}/messages/read", {"message_id": message_id}
            )
            assert status == 200
        await env.put(
            f"/chats/{FORUM}/messages/read",
            {"message_thread_id": 7, "message_id": 52},
        )
        await env.ingest(
            BOT_A,
            message(OLD, 61, "news"),
            message(FORUM, 62, "more 7", forum=True, thread=7, topic=True),
        )
        await _set(env, OLD, archived=True)

        _, summary = await env.get("/chats/summary")
        assert summary == {
            "unread": [
                {"chat_id": FORUM, "unread_count": 1, "is_archived": False},
                {"chat_id": OLD, "unread_count": 2, "is_archived": True},
            ],
            "archived_count": 1,
        }

        response = await env.post(
            "/chats/mark-read", {"chat_ids": [FORUM, OLD, OLD, MID, PRIVATE_B, 12345]}
        )
        assert response.status_code == 200, response.text
        items = {chat["id"]: chat for chat in response.json()["items"]}
        assert sorted(items) == sorted([FORUM, OLD, MID])  # alice cannot see the rest
        assert all(chat["unread_count"] == 0 for chat in items.values())
        assert items[FORUM]["read_messages"] == [  # one pointer per topic
            {"message_thread_id": 1, "message_id": 51},
            {"message_thread_id": 7, "message_id": 62},
            {"message_thread_id": 9, "message_id": 53},
        ]
        assert items[MID]["read_messages"] == [
            {"message_thread_id": 1, "message_id": 11}
        ]
        _, summary = await env.get("/chats/summary")
        assert summary == {"unread": [], "archived_count": 1}

        # bob has his own pointers and can see PRIVATE_B
        env.login("bob")
        response = await env.post("/chats/mark-read", {"chat_ids": [PRIVATE_B]})
        assert response.json()["items"][0]["read_messages"] == [
            {"message_thread_id": 1, "message_id": 31}
        ]
        _, chat = await env.get(f"/chats/{OLD}")
        assert chat["read_messages"] == []

        for bad in ([], list(range(201))):
            response = await env.post("/chats/mark-read", {"chat_ids": bad})
            assert response.status_code == 422


def test_mark_read_and_summary(db_url: str) -> None:
    asyncio.run(_mark_read(db_url))


# --- folders ----------------------------------------------------------------------------------


async def _folders(db_url: str) -> tuple[int, int]:
    async with Env(db_url) as env:
        await _seed(env)
        env.login("alice")

        status, body = await env.get("/folders")
        assert status == 200
        assert body == {"folders": [], "max_folders": 20, "max_chats": 200}

        response = await env.post(
            "/folders", {"name": "  Work ", "chat_ids": [OLD, NEW, NEW, PRIVATE_B]}
        )
        assert response.status_code == 201, response.text
        work = response.json()
        # trimmed name, no duplicates, the chat alice cannot see is ignored
        assert (work["name"], work["chat_ids"]) == ("Work", [NEW, OLD])
        other = (await env.post("/folders", {"name": "Other"})).json()

        assert await _chat_ids(env, folder_id=work["id"]) == [NEW, OLD]
        await _set(env, OLD, pinned=True)
        assert await _chat_ids(env, folder_id=work["id"]) == [OLD, NEW]
        await _set(env, NEW, archived=True)  # a folder still shows its archived chats
        assert await _chat_ids(env, folder_id=work["id"]) == [OLD, NEW]
        assert await _chat_ids(env, folder_id=other["id"]) == []

        status, body = await env.put(f"/folders/{work['id']}/chats/{MID}", {})
        assert (status, body["chat_ids"]) == (200, [NEW, MID, OLD])
        status, body = await env.put(f"/folders/{work['id']}/chats/{MID}", {})
        assert (status, body["chat_ids"]) == (200, [NEW, MID, OLD])  # idempotent
        status, _ = await env.put(f"/folders/{work['id']}/chats/{PRIVATE_B}", {})
        assert status == 404
        response = await env.client.delete(
            f"/telegram/folders/{work['id']}/chats/{MID}"
        )
        assert response.json()["chat_ids"] == [NEW, OLD]

        status, body = await env.patch(
            f"/folders/{work['id']}", {"name": "Team", "chat_ids": [MID]}
        )
        assert (status, body["name"], body["chat_ids"]) == (200, "Team", [MID])
        status, body = await env.patch(f"/folders/{work['id']}", {"name": "Team 2"})
        assert (status, body["name"], body["chat_ids"]) == (200, "Team 2", [MID])
        status, body = await env.patch(f"/folders/{work['id']}", {"chat_ids": []})
        assert (status, body["chat_ids"]) == (200, [])

        for bad in ("", "   ", "x" * 33):
            assert (await env.post("/folders", {"name": bad})).status_code == 422
            status, _ = await env.patch(f"/folders/{work['id']}", {"name": bad})
            assert status == 422

        status, body = await env.put(
            "/folders/order", {"ids": [other["id"], work["id"]]}
        )
        assert [f["name"] for f in body["folders"]] == ["Other", "Team 2"]
        for bad_ids in ([other["id"]], [other["id"], other["id"]], [1, 2, 999]):
            status, _ = await env.put("/folders/order", {"ids": bad_ids})
            assert status == 400

        # somebody else's folder does not exist
        env.login("bob")
        assert (await env.get("/folders"))[1]["folders"] == []
        for status in (
            (await env.patch(f"/folders/{work['id']}", {"name": "x"}))[0],
            (await env.put(f"/folders/{work['id']}/chats/{MID}", {}))[0],
            await env.delete(f"/folders/{work['id']}"),
            await env.delete(f"/folders/{work['id']}/chats/{MID}"),
            (await env.get("/chats", folder_id=work["id"]))[0],
        ):
            assert status == 404

        env.login("alice")
        assert await env.delete(f"/folders/{work['id']}") == 204
        _, body = await env.get("/folders")
        assert [f["name"] for f in body["folders"]] == ["Other"]
        return work["id"], other["id"]


def test_folders(db_url: str) -> None:
    asyncio.run(_folders(db_url))


async def _folder_limits(db_url: str) -> None:
    async with Env(db_url) as env:
        await env.add_user("alice")
        await env.add_bots(BOT_A, links={"alice": {BOT_A: UserBotRole.OWNER}})
        chats = [-(5000 + n) for n in range(201)]
        await env.ingest(BOT_A, *[message(chat, 1, "hi") for chat in chats])
        env.login("alice")

        full = (
            await env.post("/folders", {"name": "Full", "chat_ids": chats[:200]})
        ).json()
        assert len(full["chat_ids"]) == 200
        status, body = await env.put(f"/folders/{full['id']}/chats/{chats[200]}", {})
        assert status == 409 and "200" in body["detail"]
        status, _ = await env.patch(f"/folders/{full['id']}", {"chat_ids": chats})
        assert status == 409
        response = await env.post("/folders", {"name": "Big", "chat_ids": chats})
        assert response.status_code == 409
        _, body = await env.get("/folders")  # the failed creation left nothing behind
        assert [f["name"] for f in body["folders"]] == ["Full"]

        for n in range(19):
            assert (await env.post("/folders", {"name": f"f{n}"})).status_code == 201
        response = await env.post("/folders", {"name": "one too many"})
        assert response.status_code == 409 and "20" in response.json()["detail"]
        _, body = await env.get("/folders")
        assert len(body["folders"]) == 20


def test_folder_limits(db_url: str) -> None:
    assert (settings.MAX_USER_FOLDERS, settings.MAX_FOLDER_CHATS) == (20, 200)
    asyncio.run(_folder_limits(db_url))


@pytest.mark.parametrize("path", ["/folders", "/chats/summary"])
def test_organizer_needs_a_login(path: str) -> None:
    from fastapi.testclient import TestClient

    from app.main import app

    assert TestClient(app).get(f"/telegram{path}").status_code in (401, 403)
