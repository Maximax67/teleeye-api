"""Make read positions per thread

Revision ID: c7065bdeaeb9
Revises: 8d93b754dc25
Create Date: 2026-12-27 08:32:57.156711

read_messages had the primary key (user_id, chat_id): one read position per
chat, although the table already has message_thread_id. The key now includes
it, so forum chats keep one position per topic and other chats one, under
thread 1. Existing rows are kept as they are.

The new API writes with ON CONFLICT (user_id, chat_id, message_thread_id), so
upgrade BEFORE starting it. Written by hand: autogenerate does not detect
primary key changes.
"""
from typing import Sequence, Union

from alembic import context, op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c7065bdeaeb9'
down_revision: Union[str, Sequence[str], None] = '8d93b754dc25'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _set_primary_key(columns: list[str]) -> None:
    """Give read_messages this primary key; nothing to do if it already has it."""
    name = "read_messages_pkey"  # PostgreSQL's default name for it
    if not context.is_offline_mode():
        current = sa.inspect(op.get_bind()).get_pk_constraint("read_messages")
        if set(current["constrained_columns"]) == set(columns):
            return  # already changed by hand
        name = current["name"] or name
    op.drop_constraint(name, "read_messages", type_="primary")
    op.create_primary_key("read_messages_pkey", "read_messages", columns)


def upgrade() -> None:
    """Upgrade schema."""
    _set_primary_key(["user_id", "chat_id", "message_thread_id"])
    op.create_index(
        "ix_read_messages_user_updated",
        "read_messages",
        ["user_id", "updated_at"],
        unique=False,
        if_not_exists=True,
    )
    op.create_index(
        "ix_telegram_messages_edit_date",
        "telegram_messages",
        ["edit_date"],
        unique=False,
        if_not_exists=True,
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(
        "ix_telegram_messages_edit_date",
        table_name="telegram_messages",
        if_exists=True,
    )
    op.drop_index(
        "ix_read_messages_user_updated", table_name="read_messages", if_exists=True
    )
    # The old key allows one row per (user, chat): keep each chat's latest position.
    op.execute(
        """
        DELETE FROM read_messages WHERE EXISTS (
            SELECT 1 FROM read_messages AS newer
             WHERE newer.user_id = read_messages.user_id
               AND newer.chat_id = read_messages.chat_id
               AND (newer.updated_at, newer.message_thread_id)
                   > (read_messages.updated_at, read_messages.message_thread_id)
        )
        """
    )
    _set_primary_key(["user_id", "chat_id"])
