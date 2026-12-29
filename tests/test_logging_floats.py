"""Messages that carry floats (locations, venues) used to be lost by the entity logger."""

import asyncio

from sqlalchemy import select

from app.core.enums import MessageType
from app.db.models.telegram.message import TelegramMessage
from tests.api_env import Env, message

CHAT = -1001


async def _scenario(db_url: str) -> None:
    async with Env(db_url) as env:
        await env.add_bots(101)
        await env.ingest(
            101,
            message(CHAT, 1, None, location={"latitude": 48.8584, "longitude": 2.2945}),
            message(
                CHAT,
                2,
                None,
                venue={
                    "location": {"latitude": 48.8606, "longitude": 2.3376},
                    "title": "Louvre",
                    "address": "Rue de Rivoli",
                },
            ),
            message(
                CHAT,
                3,
                None,
                location={
                    "latitude": 1.5,
                    "longitude": 2.5,
                    "live_period": 600,
                    "heading": 90,
                },
            ),
        )

        async with env.factory() as db:
            rows = (
                await db.execute(
                    select(TelegramMessage.id, TelegramMessage.message_type).order_by(
                        TelegramMessage.id
                    )
                )
            ).all()

        assert [(r[0], r[1]) for r in rows] == [
            (1, MessageType.LOCATION),
            (2, MessageType.VENUE),
            (3, MessageType.LOCATION),
        ]


def test_location_and_venue_messages_are_logged(db_url: str) -> None:
    asyncio.run(_scenario(db_url))
