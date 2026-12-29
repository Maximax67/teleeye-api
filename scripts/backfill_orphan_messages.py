"""Link "orphaned" messages to the bots that saw them.

Before the fix of ``check_entities`` (see API_CHANGES.md), a message whose id had already
been logged by the same bot in *another* chat was stored in ``telegram_messages`` but never
linked in ``bot_messages``. Every list endpoint requires that link, so those messages are in
the database but invisible. This script repairs existing data.

A message that nobody linked does not record which bot received it, so the script infers it
from the chat:

* default: link the orphan to the chat's bot **only if exactly one bot has ever logged
  messages in that chat** (safe: no visibility is widened);
* ``--all-bots``: also link orphans of chats seen by several bots to *all* of those bots
  (may show a message to users of a bot that never actually received it - opt in only if
  that is acceptable).

Usage (from the repository root, with the same environment variables as the API)::

    python -m scripts.backfill_orphan_messages --dry-run
    python -m scripts.backfill_orphan_messages
    python -m scripts.backfill_orphan_messages --all-bots
"""

import argparse
import asyncio
from collections.abc import Sequence
from typing import Any

from sqlalchemy import and_, distinct, exists, func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

import app.db.models  # noqa: F401  (register every table on Base.metadata)
from app.db.models.telegram.bot_message import BotMessage
from app.db.models.telegram.message import TelegramMessage
from app.db.session import async_session, engine


def _orphans_stmt() -> Any:
    tm, bm = TelegramMessage, BotMessage
    return select(tm.chat_id.label("chat_id"), tm.id.label("message_id")).where(
        ~exists().where(and_(bm.chat_id == tm.chat_id, bm.message_id == tm.id))
    )


async def backfill(
    db: AsyncSession, *, all_bots: bool, dry_run: bool
) -> dict[str, int]:
    bm = BotMessage
    orphans = _orphans_stmt().subquery("orphans")

    total_orphans = (
        await db.execute(select(func.count()).select_from(orphans))
    ).scalar_one()

    # chat -> bots that have logged at least one message there
    chat_bots = select(
        bm.chat_id.label("chat_id"), bm.bot_id.label("bot_id")
    ).distinct()
    single_bot_chats = (
        select(bm.chat_id.label("chat_id"), func.min(bm.bot_id).label("bot_id"))
        .group_by(bm.chat_id)
        .having(func.count(distinct(bm.bot_id)) == 1)
        .subquery("single_bot_chats")
    )
    many_bot_chats = (
        select(bm.chat_id.label("chat_id"))
        .group_by(bm.chat_id)
        .having(func.count(distinct(bm.bot_id)) > 1)
        .subquery("many_bot_chats")
    )
    chat_bots_sub = chat_bots.subquery("chat_bots")

    single_links = select(
        single_bot_chats.c.bot_id, orphans.c.chat_id, orphans.c.message_id
    ).join(single_bot_chats, single_bot_chats.c.chat_id == orphans.c.chat_id)
    many_links = (
        select(chat_bots_sub.c.bot_id, orphans.c.chat_id, orphans.c.message_id)
        .join(many_bot_chats, many_bot_chats.c.chat_id == orphans.c.chat_id)
        .join(chat_bots_sub, chat_bots_sub.c.chat_id == orphans.c.chat_id)
    )

    n_single = (
        await db.execute(
            select(func.count()).select_from(
                select(orphans.c.message_id)
                .join(single_bot_chats, single_bot_chats.c.chat_id == orphans.c.chat_id)
                .subquery()
            )
        )
    ).scalar_one()
    n_ambiguous = (
        await db.execute(
            select(func.count()).select_from(
                select(orphans.c.message_id)
                .join(many_bot_chats, many_bot_chats.c.chat_id == orphans.c.chat_id)
                .subquery()
            )
        )
    ).scalar_one()
    n_unlinkable = (
        total_orphans - n_single - n_ambiguous
    )  # chats where no bot has any row

    columns = ["bot_id", "chat_id", "message_id"]
    linked = 0
    if not dry_run:
        res = await db.execute(insert(bm).from_select(columns, single_links))
        linked += int(res.rowcount or 0)  # type: ignore[attr-defined]
        if all_bots:
            res = await db.execute(insert(bm).from_select(columns, many_links))
            linked += int(res.rowcount or 0)  # type: ignore[attr-defined]
        await db.commit()

    return {
        "orphan_messages": total_orphans,
        "in_single_bot_chats": n_single,
        "in_multi_bot_chats": n_ambiguous,
        "in_chats_without_any_bot": n_unlinkable,
        "bot_links_created": linked,
    }


async def _main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--dry-run", action="store_true", help="only report counts")
    parser.add_argument(
        "--all-bots",
        action="store_true",
        help="link orphans of multi-bot chats to every bot of the chat",
    )
    args = parser.parse_args(argv)

    try:
        async with async_session() as db:
            report = await backfill(db, all_bots=args.all_bots, dry_run=args.dry_run)
    finally:
        await engine.dispose()

    for key, value in report.items():
        print(f"{key}: {value}")
    if args.dry_run:
        print("(dry run - nothing was written)")
    elif report["in_multi_bot_chats"] and not args.all_bots:
        print(
            "Chats seen by several bots were skipped; rerun with --all-bots to link them."
        )


if __name__ == "__main__":
    asyncio.run(_main())
