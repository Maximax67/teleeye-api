"""How each user organises their chat list: pins, archive, folders and unread badges.

All of it is private to one TeleEye user and never touches Telegram. Chats the caller
can no longer see (a bot was removed, say) are left out of every answer, but their folder
entries are kept, so they come back together with the bot.
"""

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException
from sqlalchemy import DateTime, delete, func, literal, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.settings import settings
from app.db.models.telegram.chat import TelegramChat
from app.db.models.telegram.chat_folder import ChatFolder, ChatFolderItem
from app.db.models.telegram.chat_preference import ChatPreference
from app.db.models.telegram.read_messages import ReadMessages
from app.db.models.user import User
from app.services.telegram.access import Access, chat_has_visible_message
from app.services.telegram.read_state import (
    chat_total,
    load_pointers,
    newest_visible_ids,
    unread_counts,
)
from app.services.telegram.upsert import dialect_insert

FOLDER_NOT_FOUND = "Folder not found"


def epoch(moment: datetime) -> float:
    """Unix seconds; SQLite hands back naive datetimes, which are UTC."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)

    return moment.timestamp()


async def visible_chat_ids(
    db: AsyncSession, access: Access, chat_ids: Sequence[int]
) -> set[int]:
    """The subset of ``chat_ids`` the caller can see."""
    if not chat_ids:
        return set()

    result = await db.execute(
        select(TelegramChat.id).where(
            TelegramChat.id.in_(list(chat_ids)),
            chat_has_visible_message(access, TelegramChat.id),
        )
    )

    return {int(chat_id) for chat_id in result.scalars()}


# --- pins and archive -------------------------------------------------------------------------


async def load_preferences(
    db: AsyncSession, user_id: int, chat_ids: Sequence[int]
) -> dict[int, ChatPreference]:
    if not chat_ids:
        return {}

    result = await db.execute(
        select(ChatPreference).where(
            ChatPreference.user_id == user_id,
            ChatPreference.chat_id.in_(list(chat_ids)),
        )
    )

    return {int(row.chat_id): row for row in result.scalars()}


async def set_preferences(
    db: AsyncSession,
    user_id: int,
    chat_id: int,
    *,
    pinned: bool | None = None,
    archived: bool | None = None,
) -> None:
    """Change only what is given. Archiving also unpins, unless ``pinned`` is given.

    Pinning a pinned chat keeps its place. The caller commits.
    """
    now = datetime.now(UTC)
    values: dict[str, Any] = {
        "user_id": user_id,
        "chat_id": chat_id,
        "pinned_at": None,
        "is_archived": False,
        "created_at": now,
        "updated_at": now,
    }
    changes: dict[str, Any] = {"updated_at": now}

    if archived is not None:
        values["is_archived"] = changes["is_archived"] = archived
        if archived and pinned is None:
            changes["pinned_at"] = None

    if pinned is not None:
        values["pinned_at"] = now if pinned else None
        changes["pinned_at"] = (
            func.coalesce(
                ChatPreference.pinned_at, literal(now, DateTime(timezone=True))
            )
            if pinned
            else None
        )

    stmt = dialect_insert(db)(ChatPreference).values(values)
    await db.execute(
        stmt.on_conflict_do_update(
            index_elements=[ChatPreference.user_id, ChatPreference.chat_id],
            set_=changes,
        )
    )


# --- unread badges ----------------------------------------------------------------------------


async def unread_summary(db: AsyncSession, access: Access) -> dict[str, Any]:
    """Every chat with unread messages, and how many chats are archived.

    The chat list is paginated, so folder and archive badges cannot be counted from it.
    """
    result = await db.execute(
        select(ReadMessages.chat_id)
        .where(ReadMessages.user_id == access.user_id)
        .distinct()
    )
    opened = [int(chat_id) for chat_id in result.scalars()]
    pointers = await load_pointers(db, access.user_id, opened)

    # most chats are fully read: skip those whose newest message is at or below every pointer
    newest = {
        chat_id: last_id
        for chat_id, last_id in (await newest_visible_ids(db, access, opened)).items()
        if last_id > min(pointers[chat_id].values())
    }

    forums: set[int] = set()
    if newest:
        forums = {
            int(chat_id)
            for chat_id in (
                await db.execute(
                    select(TelegramChat.id).where(
                        TelegramChat.id.in_(list(newest)),
                        TelegramChat.is_forum.is_(True),
                    )
                )
            ).scalars()
        }

    counts = await unread_counts(
        db,
        access,
        [(chat_id, chat_id in forums, last_id) for chat_id, last_id in newest.items()],
        pointers,
    )
    totals = {chat_id: chat_total(per_thread) for chat_id, per_thread in counts.items()}
    unread_ids = sorted(chat_id for chat_id, total in totals.items() if total > 0)
    preferences = await load_preferences(db, access.user_id, unread_ids)

    archived_count = (
        await db.execute(
            select(func.count())
            .select_from(ChatPreference)
            .where(
                ChatPreference.user_id == access.user_id,
                ChatPreference.is_archived.is_(True),
                chat_has_visible_message(access, ChatPreference.chat_id),
            )
        )
    ).scalar_one()

    return {
        "unread": [
            {
                "chat_id": chat_id,
                "unread_count": totals[chat_id],
                "is_archived": bool(
                    chat_id in preferences and preferences[chat_id].is_archived
                ),
            }
            for chat_id in unread_ids
        ],
        "archived_count": int(archived_count),
    }


# --- folders ----------------------------------------------------------------------------------


def _folder_full() -> HTTPException:
    return HTTPException(
        status_code=409,
        detail=f"A folder can hold at most {settings.MAX_FOLDER_CHATS} chats",
    )


async def _folder_dto(
    db: AsyncSession, access: Access, folder: ChatFolder
) -> dict[str, Any]:
    result = await db.execute(
        select(ChatFolderItem.chat_id)
        .where(
            ChatFolderItem.folder_id == folder.id,
            chat_has_visible_message(access, ChatFolderItem.chat_id),
        )
        .order_by(ChatFolderItem.chat_id)
    )

    return {
        "id": folder.id,
        "name": folder.name,
        "chat_ids": [int(chat_id) for chat_id in result.scalars()],
    }


async def list_folders(db: AsyncSession, access: Access) -> list[dict[str, Any]]:
    folders = (
        await db.execute(
            select(ChatFolder)
            .where(ChatFolder.user_id == access.user_id)
            .order_by(ChatFolder.position, ChatFolder.id)
        )
    ).scalars()
    out: dict[int, dict[str, Any]] = {
        folder.id: {"id": folder.id, "name": folder.name, "chat_ids": []}
        for folder in folders
    }

    if out:
        items = await db.execute(
            select(ChatFolderItem.folder_id, ChatFolderItem.chat_id)
            .where(
                ChatFolderItem.folder_id.in_(list(out)),
                chat_has_visible_message(access, ChatFolderItem.chat_id),
            )
            .order_by(ChatFolderItem.folder_id, ChatFolderItem.chat_id)
        )
        for folder_id, chat_id in items.all():
            out[int(folder_id)]["chat_ids"].append(int(chat_id))

    return list(out.values())


async def get_folder(
    db: AsyncSession, access: Access, folder_id: int, *, lock: bool = False
) -> ChatFolder:
    """The caller's folder, or 404. ``lock`` serialises changes to it until commit."""
    stmt = select(ChatFolder).where(
        ChatFolder.id == folder_id, ChatFolder.user_id == access.user_id
    )
    if lock:
        stmt = stmt.with_for_update(key_share=True)

    folder = (await db.execute(stmt)).scalar_one_or_none()
    if folder is None:
        raise HTTPException(status_code=404, detail=FOLDER_NOT_FOUND)

    return folder


async def _replace_chats(
    db: AsyncSession, access: Access, folder_id: int, chat_ids: Sequence[int]
) -> None:
    """Make ``chat_ids`` the folder's (visible) chats; ids the caller cannot see are ignored."""
    wanted = await visible_chat_ids(db, access, chat_ids)
    if len(wanted) > settings.MAX_FOLDER_CHATS:
        raise _folder_full()

    await db.execute(
        delete(ChatFolderItem)
        .where(
            ChatFolderItem.folder_id == folder_id,
            ChatFolderItem.chat_id.not_in(wanted),
            chat_has_visible_message(access, ChatFolderItem.chat_id),
        )
        .execution_options(synchronize_session=False)
    )
    await _insert_items(db, folder_id, sorted(wanted))


async def _insert_items(
    db: AsyncSession, folder_id: int, chat_ids: Sequence[int]
) -> None:
    if not chat_ids:
        return

    await db.execute(
        dialect_insert(db)(ChatFolderItem)
        .values([{"folder_id": folder_id, "chat_id": c} for c in chat_ids])
        .on_conflict_do_nothing()
    )


async def create_folder(
    db: AsyncSession, access: Access, name: str, chat_ids: Sequence[int]
) -> dict[str, Any]:
    # one folder creation per user at a time, so the limit holds
    await db.execute(
        select(User.id).where(User.id == access.user_id).with_for_update(key_share=True)
    )
    count, last_position = (
        await db.execute(
            select(func.count(), func.max(ChatFolder.position)).where(
                ChatFolder.user_id == access.user_id
            )
        )
    ).one()
    if count >= settings.MAX_USER_FOLDERS:
        raise HTTPException(
            status_code=409,
            detail=f"You can have at most {settings.MAX_USER_FOLDERS} folders",
        )

    folder = ChatFolder(
        user_id=access.user_id,
        name=name,
        position=0 if last_position is None else last_position + 1,
    )
    db.add(folder)
    await db.flush()
    await _replace_chats(db, access, folder.id, chat_ids)
    dto = await _folder_dto(db, access, folder)
    await db.commit()

    return dto


async def update_folder(
    db: AsyncSession,
    access: Access,
    folder_id: int,
    name: str | None,
    chat_ids: Sequence[int] | None,
) -> dict[str, Any]:
    folder = await get_folder(db, access, folder_id, lock=True)
    if name is not None:
        folder.name = name
    if chat_ids is not None:
        await _replace_chats(db, access, folder.id, chat_ids)

    await db.flush()
    dto = await _folder_dto(db, access, folder)
    await db.commit()

    return dto


async def delete_folder(db: AsyncSession, access: Access, folder_id: int) -> None:
    folder = await get_folder(db, access, folder_id, lock=True)
    # SQLite does not cascade unless foreign keys are switched on
    await db.execute(
        delete(ChatFolderItem).where(ChatFolderItem.folder_id == folder.id)
    )
    await db.delete(folder)
    await db.commit()


async def add_chat(
    db: AsyncSession, access: Access, folder_id: int, chat_id: int
) -> dict[str, Any]:
    folder = await get_folder(db, access, folder_id, lock=True)
    if not await visible_chat_ids(db, access, [chat_id]):
        raise HTTPException(status_code=404, detail="Chat not found")

    dto = await _folder_dto(db, access, folder)
    if chat_id not in dto["chat_ids"]:
        if len(dto["chat_ids"]) >= settings.MAX_FOLDER_CHATS:
            raise _folder_full()

        await _insert_items(db, folder.id, [chat_id])
        dto = await _folder_dto(db, access, folder)

    await db.commit()

    return dto


async def remove_chat(
    db: AsyncSession, access: Access, folder_id: int, chat_id: int
) -> dict[str, Any]:
    folder = await get_folder(db, access, folder_id, lock=True)
    await db.execute(
        delete(ChatFolderItem).where(
            ChatFolderItem.folder_id == folder.id, ChatFolderItem.chat_id == chat_id
        )
    )
    dto = await _folder_dto(db, access, folder)
    await db.commit()

    return dto


async def reorder_folders(
    db: AsyncSession, access: Access, folder_ids: Sequence[int]
) -> None:
    folders = {
        folder.id: folder
        for folder in (
            await db.execute(
                select(ChatFolder)
                .where(ChatFolder.user_id == access.user_id)
                .with_for_update(key_share=True)
            )
        ).scalars()
    }
    if sorted(folder_ids) != sorted(folders):
        raise HTTPException(
            status_code=400, detail="ids must list every folder exactly once"
        )

    for position, folder_id in enumerate(folder_ids):
        folders[folder_id].position = position

    await db.commit()
