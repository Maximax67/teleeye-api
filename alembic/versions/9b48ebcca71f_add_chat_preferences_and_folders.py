"""add chat preferences and folders

Revision ID: 9b48ebcca71f
Revises: c7065bdeaeb9
Create Date: 2026-12-28 06:22:51.440869

New tables for how each user organises the chat list: pinned and archived chats
(chat_preferences) and folders (chat_folders, chat_folder_items). Only new
tables: no existing data is touched.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "9b48ebcca71f"
down_revision: str | Sequence[str] | None = "c7065bdeaeb9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "chat_folders",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=32), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_chat_folders_user_id"), "chat_folders", ["user_id"], unique=False
    )
    op.create_table(
        "chat_folder_items",
        sa.Column("folder_id", sa.Integer(), nullable=False),
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(["chat_id"], ["telegram_chats.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["folder_id"], ["chat_folders.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("folder_id", "chat_id"),
    )
    op.create_table(
        "chat_preferences",
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("pinned_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("is_archived", sa.Boolean(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["chat_id"], ["telegram_chats.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("user_id", "chat_id"),
    )
    op.create_index(
        "ix_chat_preferences_user_updated",
        "chat_preferences",
        ["user_id", "updated_at"],
        unique=False,
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index("ix_chat_preferences_user_updated", table_name="chat_preferences")
    op.drop_table("chat_preferences")
    op.drop_table("chat_folder_items")
    op.drop_index(op.f("ix_chat_folders_user_id"), table_name="chat_folders")
    op.drop_table("chat_folders")
