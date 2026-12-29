from typing import TYPE_CHECKING

from sqlalchemy import BigInteger, ForeignKey, Index
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base
from app.db.mixins import TimestampMixin

if TYPE_CHECKING:
    from app.db.models.telegram.chat import TelegramChat
    from app.db.models.user import User


class ReadMessages(Base, TimestampMixin):
    __tablename__ = "read_messages"
    __table_args__ = (Index("ix_read_messages_user_updated", "user_id", "updated_at"),)

    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    chat_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("telegram_chats.id", ondelete="CASCADE"),
        primary_key=True,
    )

    # Effective topic for forum chats, 1 for every other chat (one pointer per chat).
    message_thread_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, default=1, autoincrement=False
    )
    message_id: Mapped[int] = mapped_column(BigInteger, nullable=False)

    user: Mapped["User"] = relationship(back_populates="read_messages")
    chat: Mapped["TelegramChat"] = relationship(back_populates="read_messages")
