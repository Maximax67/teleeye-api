from datetime import datetime, timezone
from typing import TYPE_CHECKING
from sqlalchemy import (
    BigInteger,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship
from app.db.base import Base

if TYPE_CHECKING:
    from app.db.models.telegram.bot import Bot
    from app.db.models.telegram.message import TelegramMessage


class BotMessage(Base):
    __tablename__ = "bot_messages"
    __table_args__ = (
        ForeignKeyConstraint(
            ["chat_id", "message_id"],
            ["telegram_messages.chat_id", "telegram_messages.id"],
            ondelete="CASCADE",
        ),
        # The primary key starts with bot_id; visibility checks and paging filter by
        # (chat_id, message_id) first.
        Index("ix_bot_messages_chat_id_message_id", "chat_id", "message_id"),
        Index("ix_bot_messages_timestamp", "timestamp"),
    )

    bot_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("bots.id", ondelete="CASCADE"),
        primary_key=True,
        index=True,
    )
    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    message_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    # Assigned in Python at insert time (not the database's transaction clock), so that
    # "changed since" queries compare against the moment the row was actually written.
    timestamp: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
        nullable=False,
    )

    bot: Mapped["Bot"] = relationship(back_populates="messages")
    message: Mapped["TelegramMessage"] = relationship(back_populates="bots")
