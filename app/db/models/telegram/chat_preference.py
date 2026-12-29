from datetime import datetime

from sqlalchemy import BigInteger, DateTime, ForeignKey, Index
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.mixins import TimestampMixin


class ChatPreference(Base, TimestampMixin):
    """How one user organises one chat (pinned, archived). Private to that user.

    A row is kept when everything is switched off again: its ``updated_at`` is what
    tells the user's other devices about the change.
    """

    __tablename__ = "chat_preferences"
    __table_args__ = (
        Index("ix_chat_preferences_user_updated", "user_id", "updated_at"),
    )

    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    chat_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("telegram_chats.id", ondelete="CASCADE"),
        primary_key=True,
    )

    # When the user pinned the chat (the newest pin is listed first); NULL = not pinned.
    pinned_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    is_archived: Mapped[bool] = mapped_column(default=False, nullable=False)
