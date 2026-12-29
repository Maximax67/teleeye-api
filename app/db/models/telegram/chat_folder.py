from sqlalchemy import BigInteger, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.mixins import TimestampMixin

FOLDER_NAME_MAX = 32


class ChatFolder(Base, TimestampMixin):
    """A named group of chats, private to one user."""

    __tablename__ = "chat_folders"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(FOLDER_NAME_MAX), nullable=False)
    position: Mapped[int] = mapped_column(default=0, nullable=False)


class ChatFolderItem(Base):
    """One chat of one folder."""

    __tablename__ = "chat_folder_items"

    folder_id: Mapped[int] = mapped_column(
        ForeignKey("chat_folders.id", ondelete="CASCADE"),
        primary_key=True,
    )
    chat_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("telegram_chats.id", ondelete="CASCADE"),
        primary_key=True,
    )
