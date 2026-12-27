from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.telegram.bot import Bot
from app.db.models.telegram.user import TelegramUser


async def create_bots(db: AsyncSession, *bot_ids: int) -> None:
    """Insert the rows a bot needs (Postgres enforces the foreign keys, SQLite does not)."""
    for bot_id in bot_ids:
        db.add(
            TelegramUser(
                id=bot_id,
                first_name=f"bot{bot_id}",
                username=f"bot{bot_id}_bot",
                is_bot=True,
                is_premium=False,
            )
        )
    await db.flush()
    for bot_id in bot_ids:
        db.add(
            Bot(
                id=bot_id,
                token=b"x",
                can_join_groups=True,
                can_read_all_group_messages=False,
                supports_inline_queries=False,
                can_connect_to_business=False,
                has_main_web_app=False,
            )
        )
    await db.commit()
