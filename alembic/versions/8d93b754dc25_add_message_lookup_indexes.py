"""Add message lookup indexes

Revision ID: 8d93b754dc25
Revises: 79d92a6db6ff
Create Date: 2026-12-27 08:32:56.610566

Every list endpoint looks messages up by (chat_id, message id). The primary
keys start with bot_id / id, so they cannot serve that.

if_not_exists: these indexes were first handed out as a plain SQL script. A
database where that script was run by hand upgrades cleanly too.
"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = '8d93b754dc25'
down_revision: Union[str, Sequence[str], None] = '79d92a6db6ff'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_index(
        "ix_bot_messages_chat_id_message_id",
        "bot_messages",
        ["chat_id", "message_id"],
        unique=False,
        if_not_exists=True,
    )
    op.create_index(
        "ix_bot_messages_timestamp",
        "bot_messages",
        ["timestamp"],
        unique=False,
        if_not_exists=True,
    )
    op.create_index(
        "ix_telegram_messages_chat_id_id",
        "telegram_messages",
        ["chat_id", "id"],
        unique=False,
        if_not_exists=True,
    )
    op.create_index(
        "ix_telegram_messages_chat_thread_id",
        "telegram_messages",
        ["chat_id", "message_thread_id", "id"],
        unique=False,
        if_not_exists=True,
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(
        "ix_telegram_messages_chat_thread_id",
        table_name="telegram_messages",
        if_exists=True,
    )
    op.drop_index(
        "ix_telegram_messages_chat_id_id",
        table_name="telegram_messages",
        if_exists=True,
    )
    op.drop_index(
        "ix_bot_messages_timestamp", table_name="bot_messages", if_exists=True
    )
    op.drop_index(
        "ix_bot_messages_chat_id_message_id",
        table_name="bot_messages",
        if_exists=True,
    )
