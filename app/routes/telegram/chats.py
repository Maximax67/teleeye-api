import time
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi_pagination import Page, Params
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import require_authorization
from app.core.limiter import configured, limiter, user_or_ip_key
from app.core.logger import logger
from app.db.models.telegram.bot_message import BotMessage
from app.db.models.telegram.chat_preference import ChatPreference
from app.db.models.telegram.message import TelegramMessage
from app.db.models.telegram.read_messages import ReadMessages
from app.db.session import get_db
from app.schemas.auth import AuthorizedUser
from app.schemas.telegram.chat import (
    ChatPreferencesRequest,
    MarkChatsReadRequest,
    ReadRequest,
    SendMessageRequest,
)
from app.services.telegram.access import (
    GENERAL_TOPIC_ID,
    Access,
    bot_condition,
    build_access,
    visible_message,
)
from app.services.telegram.bots import get_bot_by_chat, get_bot_by_id
from app.services.telegram.chat_list import (
    build_chat_dtos,
    list_chat_rows,
    parse_chat_types,
)
from app.services.telegram.logger import log_chat_full_info
from app.services.telegram.messages import (
    chat_is_forum,
    fetch_window,
    get_message,
)
from app.services.telegram.organizer import (
    get_folder,
    set_preferences,
    unread_summary,
)
from app.services.telegram.read_state import (
    advance_pointer,
    chat_total,
    load_pointers,
    mark_all_read,
    newest_visible_id,
    unread_counts,
)
from app.services.telegram.sending import send_text_message
from app.services.telegram.threads import list_threads

router = APIRouter(prefix="/chats", tags=["telegram-chats"])

SYNC_CAP = 200
NOT_FOUND = "Chat not found or no accessible messages"

common_responses: dict[int | str, dict[str, Any]] = {
    404: {
        "description": NOT_FOUND,
        "content": {"application/json": {"example": {"detail": NOT_FOUND}}},
    },
    403: {
        "description": "Forbidden",
        "content": {"application/json": {"example": {"detail": "Forbidden"}}},
    },
    401: {
        "description": "Unauthorized",
        "content": {"application/json": {"example": {"detail": "Invalid token"}}},
    },
    400: {
        "description": "Bad request",
        "content": {
            "application/json": {"example": {"detail": "Bad request error description"}}
        },
    },
}

read_limit = limiter.limit(configured("RATE_LIMIT_READ"), key_func=user_or_ip_key)
send_limit = limiter.limit(configured("RATE_LIMIT_SEND"), key_func=user_or_ip_key)


async def _require_forum_flag(db: AsyncSession, access: Access, chat_id: int) -> bool:
    is_forum = await chat_is_forum(db, access, chat_id)
    if is_forum is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND)

    return is_forum


@router.get(
    "",
    response_model=Page[dict[str, Any]],
    responses={k: common_responses[k] for k in (400, 401, 403)},
)
@read_limit
async def list_accessible_chats(
    request: Request,
    response: Response,
    bots: str | None = Query(None),
    chat_types: str | None = Query(None),
    search: str | None = Query(None),
    archived: bool | None = Query(None),
    folder_id: int | None = Query(None, ge=1),
    current_user: AuthorizedUser = Depends(require_authorization),
    db: AsyncSession = Depends(get_db),
    params: Params = Depends(),
) -> Page[dict[str, Any]]:
    access = await build_access(db, current_user, bots)
    if folder_id is not None:
        await get_folder(db, access, folder_id)  # 404 unless it is the caller's
    total, rows = await list_chat_rows(
        db,
        access,
        chat_types=parse_chat_types(chat_types),
        search=search.strip() if search else None,
        archived=archived,
        folder_id=folder_id,
        offset=(params.page - 1) * params.size,
        limit=params.size,
    )

    return Page(
        total=total,
        items=await build_chat_dtos(db, access, rows),
        page=params.page,
        size=params.size,
        pages=max(1, (total + params.size - 1) // params.size),
    )


@router.get(
    "/sync",
    response_model=dict[str, Any],
    responses={k: common_responses[k] for k in (400, 401, 403)},
)
@read_limit
async def sync_chats(
    request: Request,
    response: Response,
    since: float | None = Query(None, ge=0),
    bots: str | None = Query(None),
    current_user: AuthorizedUser = Depends(require_authorization),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Chats changed after ``since``: a new message, an edit, a moved read pointer, or
    the caller pinning / archiving them."""
    access = await build_access(db, current_user, bots)
    server_time = time.time()

    if since is None:
        _, rows = await list_chat_rows(db, access, limit=50)
        return {
            "server_time": server_time,
            "items": await build_chat_dtos(db, access, rows),
            "truncated": False,
        }

    moment = datetime.fromtimestamp(since, tz=UTC)
    bm, tm, rm = BotMessage, TelegramMessage, ReadMessages

    chat_ids = set(
        (
            await db.execute(
                select(bm.chat_id)
                .where(bm.timestamp >= moment, bot_condition(access, bm.bot_id))
                .distinct()
            )
        ).scalars()
    )
    chat_ids |= set(
        (
            await db.execute(
                select(tm.chat_id)
                .where(tm.edit_date >= moment, visible_message(access, tm))
                .distinct()
            )
        ).scalars()
    )
    chat_ids |= set(
        (
            await db.execute(
                select(rm.chat_id)
                .where(rm.user_id == access.user_id, rm.updated_at >= moment)
                .distinct()
            )
        ).scalars()
    )
    cp = ChatPreference
    chat_ids |= set(
        (
            await db.execute(
                select(cp.chat_id).where(
                    cp.user_id == access.user_id, cp.updated_at >= moment
                )
            )
        ).scalars()
    )

    if not chat_ids:
        return {"server_time": server_time, "items": [], "truncated": False}

    _, rows = await list_chat_rows(
        db, access, chat_ids=sorted(chat_ids), limit=SYNC_CAP + 1
    )
    truncated = len(rows) > SYNC_CAP

    return {
        "server_time": server_time,
        "items": await build_chat_dtos(db, access, rows[:SYNC_CAP]),
        "truncated": truncated,
    }


@router.get(
    "/summary",
    response_model=dict[str, Any],
    responses={k: common_responses[k] for k in (400, 401, 403)},
)
@read_limit
async def get_chat_summary(
    request: Request,
    response: Response,
    bots: str | None = Query(None),
    current_user: AuthorizedUser = Depends(require_authorization),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Unread chats and the number of archived ones, for folder and archive badges."""
    access = await build_access(db, current_user, bots)

    return await unread_summary(db, access)


@router.post(
    "/mark-read",
    response_model=dict[str, Any],
    responses={k: common_responses[k] for k in (400, 401, 403)},
)
@read_limit
async def mark_chats_read(
    payload: MarkChatsReadRequest,
    request: Request,
    response: Response,
    bots: str | None = Query(None),
    current_user: AuthorizedUser = Depends(require_authorization),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Read everything in the given chats (every topic of a forum). Unknown or invisible
    chats are skipped; the answer holds the updated ``ChatDto`` of the others."""
    access = await build_access(db, current_user, bots)
    chat_ids = sorted(set(payload.chat_ids))
    _, rows = await list_chat_rows(db, access, chat_ids=chat_ids, limit=len(chat_ids))
    await mark_all_read(
        db, access, [(chat.id, bool(chat.is_forum)) for chat, _ in rows]
    )
    await db.commit()

    return {"items": await build_chat_dtos(db, access, rows)}


@router.get("/{chat_id}", response_model=dict[str, Any], responses=common_responses)
@read_limit
async def get_chat_info(
    chat_id: int,
    request: Request,
    response: Response,
    bots: str | None = Query(None),
    current_user: AuthorizedUser = Depends(require_authorization),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    access = await build_access(db, current_user, bots)
    _, rows = await list_chat_rows(db, access, chat_ids=[chat_id], limit=1)
    if not rows:
        raise HTTPException(status_code=404, detail=NOT_FOUND)

    return (await build_chat_dtos(db, access, rows))[0]


@router.patch(
    "/{chat_id}/preferences",
    response_model=dict[str, Any],
    responses=common_responses,
)
@read_limit
async def update_chat_preferences(
    chat_id: int,
    payload: ChatPreferencesRequest,
    request: Request,
    response: Response,
    bots: str | None = Query(None),
    current_user: AuthorizedUser = Depends(require_authorization),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Pin, unpin, archive or unarchive a chat for the caller only."""
    access = await build_access(db, current_user, bots)
    _, rows = await list_chat_rows(db, access, chat_ids=[chat_id], limit=1)
    if not rows:
        raise HTTPException(status_code=404, detail=NOT_FOUND)

    await set_preferences(
        db,
        access.user_id,
        chat_id,
        pinned=payload.pinned,
        archived=payload.archived,
    )
    await db.commit()

    return (await build_chat_dtos(db, access, rows))[0]


@router.get(
    "/{chat_id}/avatar",
    responses={
        **common_responses,
        502: {
            "description": "Telegram API Error",
            "content": {
                "application/json": {"example": {"detail": "Telegram API Error"}}
            },
        },
    },
)
@limiter.limit(configured("RATE_LIMIT_FILES"), key_func=user_or_ip_key)
async def get_chat_avatar(
    chat_id: int,
    request: Request,
    response: Response,
    bot_id: int | None = Query(None),
    current_user: AuthorizedUser = Depends(require_authorization),
    db: AsyncSession = Depends(get_db),
) -> Response:
    if bot_id is not None:
        telegram_bot = await get_bot_by_id(db, bot_id, current_user)
    else:
        bot_id, telegram_bot = await get_bot_by_chat(db, chat_id, current_user)

    try:
        chat_info = await telegram_bot.get_chat(chat_id)
    except Exception as e:
        logger.exception("Failed to get chat %s for its avatar", chat_id)
        raise HTTPException(status_code=502, detail="Telegram API Error") from e

    await log_chat_full_info(db, chat_info, bot_id)
    await db.commit()

    if not chat_info.photo:
        raise HTTPException(status_code=404, detail="Avatar not found")

    try:
        avatar = await chat_info.photo.get_small_file()
        avatar_bytes = await avatar.download_as_bytearray()
    except Exception as e:
        logger.exception("Failed to download the avatar of chat %s", chat_id)
        raise HTTPException(status_code=502, detail="Telegram API Error") from e

    return Response(
        content=bytes(avatar_bytes),
        media_type="image/jpeg",
        headers={"Cache-Control": "private, max-age=3600"},
    )


@router.get(
    "/{chat_id}/messages",
    response_model=dict[str, Any],
    responses=common_responses,
)
@read_limit
async def list_chat_messages(
    chat_id: int,
    request: Request,
    response: Response,
    bots: str | None = Query(None),
    message_thread_id: int | None = Query(None, ge=1),
    limit: int = Query(50, ge=1, le=200),
    before_id: int | None = Query(None),
    after_id: int | None = Query(None),
    around_id: int | None = Query(None),
    current_user: AuthorizedUser = Depends(require_authorization),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    if sum(x is not None for x in (before_id, after_id, around_id)) > 1:
        raise HTTPException(
            status_code=400,
            detail="before_id, after_id and around_id are mutually exclusive",
        )

    access = await build_access(db, current_user, bots)
    is_forum = await _require_forum_flag(db, access, chat_id)

    return await fetch_window(
        db,
        access,
        chat_id,
        is_forum,
        message_thread_id,
        limit=limit,
        before_id=before_id,
        after_id=after_id,
        around_id=around_id,
    )


@router.post(
    "/{chat_id}/messages", response_model=dict[str, Any], responses=common_responses
)
@send_limit
async def send_chat_message(
    chat_id: int,
    payload: SendMessageRequest,
    request: Request,
    response: Response,
    current_user: AuthorizedUser = Depends(require_authorization),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Send a text message to the chat with one of the caller's bots."""
    access = await build_access(db, current_user)
    is_forum = await _require_forum_flag(db, access, chat_id)

    return await send_text_message(db, access, chat_id, is_forum, payload)


@router.put(
    "/{chat_id}/messages/read",
    response_model=dict[str, Any],
    responses=common_responses,
)
@read_limit
async def mark_chat_read(
    chat_id: int,
    payload: ReadRequest,
    request: Request,
    response: Response,
    bots: str | None = Query(None),
    current_user: AuthorizedUser = Depends(require_authorization),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Move the read pointer forward (never back); a too-high ``message_id`` is clamped."""
    access = await build_access(db, current_user, bots)
    is_forum = await _require_forum_flag(db, access, chat_id)

    # Forum chats keep one pointer per topic, every other chat one pointer (thread 1).
    thread_id = (
        (payload.message_thread_id or GENERAL_TOPIC_ID)
        if is_forum
        else GENERAL_TOPIC_ID
    )
    newest = await newest_visible_id(
        db, access, chat_id, forum_thread=thread_id if is_forum else None
    )

    if newest is not None:
        target = (
            newest if payload.message_id is None else min(payload.message_id, newest)
        )
        if target > 0:
            await advance_pointer(db, access.user_id, chat_id, thread_id, target)
            await db.commit()

    pointers = await load_pointers(db, access.user_id, [chat_id])
    last_id = await newest_visible_id(db, access, chat_id)
    counts = (
        await unread_counts(db, access, [(chat_id, is_forum, last_id)], pointers)
        if last_id is not None
        else {}
    ).get(chat_id, {})

    return {
        "message_thread_id": thread_id,
        "message_id": pointers.get(chat_id, {}).get(thread_id, 0),
        "thread_unread_count": counts.get(thread_id, 0),
        "chat_unread_count": chat_total(counts),
    }


@router.delete("/{chat_id}/messages/read", status_code=204, responses=common_responses)
@read_limit
async def reset_chat_read(
    chat_id: int,
    request: Request,
    response: Response,
    message_thread_id: int | None = Query(None, ge=1),
    current_user: AuthorizedUser = Depends(require_authorization),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Forget the read pointer of one thread (or of the whole chat)."""
    access = await build_access(db, current_user)
    await _require_forum_flag(db, access, chat_id)

    rm = ReadMessages
    stmt = delete(rm).where(rm.user_id == access.user_id, rm.chat_id == chat_id)
    if message_thread_id is not None:
        stmt = stmt.where(rm.message_thread_id == message_thread_id)

    await db.execute(stmt)
    await db.commit()

    return Response(status_code=204)


@router.get(
    "/{chat_id}/messages/{message_id}",
    response_model=dict[str, Any],
    responses=common_responses,
)
@read_limit
async def get_chat_message(
    chat_id: int,
    message_id: int,
    request: Request,
    response: Response,
    bots: str | None = Query(None),
    current_user: AuthorizedUser = Depends(require_authorization),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    access = await build_access(db, current_user, bots)
    message = await get_message(db, access, chat_id, message_id)
    if message is None:
        raise HTTPException(status_code=404, detail="Message not found")

    return message


@router.get(
    "/{chat_id}/threads", response_model=dict[str, Any], responses=common_responses
)
@read_limit
async def list_chat_threads(
    chat_id: int,
    request: Request,
    response: Response,
    bots: str | None = Query(None),
    current_user: AuthorizedUser = Depends(require_authorization),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Forum topics (General always included) or the reply threads of a non-forum chat."""
    access = await build_access(db, current_user, bots)
    is_forum = await _require_forum_flag(db, access, chat_id)

    return await list_threads(db, access, chat_id, is_forum)
