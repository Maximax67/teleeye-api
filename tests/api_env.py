"""A real database + the FastAPI app, for endpoint-level tests (SQLite and PostgreSQL)."""

from types import TracebackType
from typing import Any, Self

import httpx
from sqlalchemy import update
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from telegram import Message

import app.db.models as _models  # noqa: F401  (register every table on Base.metadata)
from app.core.dependencies import require_authorization
from app.core.enums import UserBotRole, UserRole
from app.core.limiter import limiter
from app.core.settings import settings
from app.db.base import Base
from app.db.models.telegram.bot_message import BotMessage
from app.db.models.user import User
from app.db.models.user_bot import UserBot
from app.db.session import get_db
from app.main import app as fastapi_app
from app.schemas.auth import AuthorizedUser
from app.services.telegram.entity_logger import log_object
from tests.helpers import create_bots

BASE_DATE = 1_700_000_000


def message(
    chat_id: int,
    message_id: int,
    text: str | None = "m",
    *,
    sender: int = 42,
    sender_is_bot: bool = False,
    forum: bool = False,
    thread: int | None = None,
    topic: bool = False,
    title: str | None = None,
    **extra: Any,
) -> Message:
    """A Bot API message; ``date`` grows with ``message_id`` so ids and dates agree."""
    chat: dict[str, Any] = {
        "id": chat_id,
        "type": "private" if chat_id > 0 else "supergroup",
    }
    if chat_id > 0:
        chat["first_name"] = title or f"Chat {chat_id}"
    else:
        chat["title"] = title or f"Chat {chat_id}"
        if forum:
            chat["is_forum"] = True

    data: dict[str, Any] = {
        "message_id": message_id,
        "date": BASE_DATE + message_id,
        "chat": chat,
        "from": {"id": sender, "is_bot": sender_is_bot, "first_name": f"U{sender}"},
    }
    if text is not None:
        data["text"] = text
    if thread is not None:
        data["message_thread_id"] = thread
    if topic:
        data["is_topic_message"] = True
    data.update(extra)

    return Message.de_json(data)


class Env:
    """``async with Env(db_url) as env`` -> empty schema, ``env.client`` and helpers."""

    def __init__(self, db_url: str) -> None:
        self.db_url = db_url
        self.users: dict[str, AuthorizedUser] = {}
        self.current: AuthorizedUser | None = None

    async def __aenter__(self) -> Self:
        self.engine: AsyncEngine = create_async_engine(self.db_url)
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
            await conn.run_sync(Base.metadata.create_all)

        self.factory = async_sessionmaker(self.engine, expire_on_commit=False)
        fastapi_app.dependency_overrides[get_db] = self._get_db
        fastapi_app.dependency_overrides[require_authorization] = self._whoami
        for name in ("RATE_LIMIT_READ", "RATE_LIMIT_FILES", "RATE_LIMIT_SEND"):
            setattr(settings, name, "100000/minute")
        limiter.reset()
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=fastapi_app), base_url="http://test"
        )

        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.client.aclose()
        fastapi_app.dependency_overrides.clear()
        await self.engine.dispose()

    async def _get_db(self) -> Any:
        async with self.factory() as db:
            yield db

    def _whoami(self) -> AuthorizedUser:
        assert self.current is not None, "call env.login(...) first"
        return self.current

    def login(self, name: str) -> None:
        self.current = self.users[name]

    async def add_user(
        self, name: str, role: UserRole = UserRole.USER
    ) -> AuthorizedUser:
        async with self.factory() as db:
            user = User(
                email=f"{name}@example.com",
                username=name,
                password_hash="x",
                email_verified=True,
                role=role,
            )
            db.add(user)
            await db.commit()
            authorized = AuthorizedUser(
                id=user.id, role=role, is_email_verified=True, jti=f"jti-{name}"
            )

        self.users[name] = authorized
        return authorized

    async def add_bots(
        self, *bot_ids: int, links: dict[str, dict[int, UserBotRole]] | None = None
    ) -> None:
        """Create bots; ``links = {"alice": {101: UserBotRole.OWNER}}`` links users to them."""
        async with self.factory() as db:
            await create_bots(db, *bot_ids)
            for name, bots in (links or {}).items():
                for bot_id, role in bots.items():
                    db.add(
                        UserBot(user_id=self.users[name].id, bot_id=bot_id, role=role)
                    )
            await db.commit()

    async def ingest(self, bot_id: int, *messages: Message) -> None:
        """Log messages exactly like an incoming update of ``bot_id`` would."""
        async with self.factory() as db:
            for item in messages:
                await log_object(db, item, bot_id)
            await db.commit()

    async def set_timestamps(self, bot_id: int, chat_id: int, value: Any) -> None:
        async with self.factory() as db:
            await db.execute(
                update(BotMessage)
                .where(BotMessage.bot_id == bot_id, BotMessage.chat_id == chat_id)
                .values(timestamp=value)
            )
            await db.commit()

    async def session(self) -> AsyncSession:
        return self.factory()

    async def get(self, path: str, **params: Any) -> tuple[int, Any]:
        response = await self.client.get(f"/telegram{path}", params=_clean(params))
        return response.status_code, _json(response)

    async def put(
        self, path: str, body: dict[str, Any], **params: Any
    ) -> tuple[int, Any]:
        response = await self.client.put(
            f"/telegram{path}", json=body, params=_clean(params)
        )
        return response.status_code, _json(response)

    async def patch(
        self, path: str, body: dict[str, Any], **params: Any
    ) -> tuple[int, Any]:
        response = await self.client.patch(
            f"/telegram{path}", json=body, params=_clean(params)
        )
        return response.status_code, _json(response)

    async def post(self, path: str, body: dict[str, Any]) -> httpx.Response:
        return await self.client.post(f"/telegram{path}", json=body)

    async def delete(self, path: str, **params: Any) -> int:
        response = await self.client.delete(f"/telegram{path}", params=_clean(params))
        return response.status_code


def _clean(params: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in params.items() if v is not None}


def _json(response: httpx.Response) -> Any:
    return response.json() if response.content else None


def ids(page: dict[str, Any]) -> list[int]:
    return [item["message_id"] for item in page["items"]]
