"""Sending a text message through one of the caller's bots (API contract v2, section 4.6)."""

from datetime import timedelta
from typing import Any, Dict, List, Optional, Tuple

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from telegram import LinkPreviewOptions, Message, ReplyParameters
from telegram.error import (
    BadRequest,
    ChatMigrated,
    Forbidden,
    NetworkError,
    RetryAfter,
    TelegramError,
    TimedOut,
)

from app.core.logger import logger
from app.db.models.telegram.bot import Bot
from app.db.models.telegram.bot_message import BotMessage
from app.db.models.telegram.message import TelegramMessage
from app.schemas.telegram.chat import SendMessageRequest
from app.services.telegram.access import Access, bot_condition
from app.services.telegram.bots import get_telegram_bot_from_encrypted
from app.services.telegram.chat_list import sendable_bot_ids
from app.services.telegram.chats import get_message_options, serialize_message
from app.services.telegram.entity_logger import log_object
from app.services.telegram.messages import attach_bot_ids


async def candidate_bots(db: AsyncSession, access: Access, chat_id: int) -> List[int]:
    """Bots the caller may send with that have messages in the chat, most recently active first."""
    bm = BotMessage
    rows = (
        await db.execute(
            select(bm.bot_id, func.max(bm.timestamp).label("last_seen"))
            .where(bm.chat_id == chat_id, bot_condition(access, bm.bot_id))
            .group_by(bm.bot_id)
            .order_by(func.max(bm.timestamp).desc(), bm.bot_id)
        )
    ).all()

    sendable = await sendable_bot_ids(db, access)

    return [
        int(bot_id) for bot_id, _ in rows if sendable is None or int(bot_id) in sendable
    ]


def _cannot_write_here(error: TelegramError) -> bool:
    """True when another bot of the chat might still manage to send the message."""
    if isinstance(error, Forbidden):
        return True

    return isinstance(error, BadRequest) and "chat not found" in error.message.lower()


def _http_error(error: TelegramError) -> HTTPException:
    if isinstance(error, RetryAfter):
        retry = error.retry_after
        waited = retry.total_seconds() if isinstance(retry, timedelta) else retry
        seconds = int(waited) + 1
        return HTTPException(
            status_code=429,
            detail=f"Telegram asked to wait {seconds} s: {error.message}",
            headers={"Retry-After": str(seconds)},
        )
    if isinstance(error, ChatMigrated):
        return HTTPException(
            status_code=400,
            detail=f"The group was upgraded to a supergroup (new chat id {error.new_chat_id})",
        )
    if isinstance(error, Forbidden):
        return HTTPException(status_code=403, detail=error.message)
    if isinstance(error, BadRequest):
        return HTTPException(status_code=400, detail=error.message)
    if isinstance(error, (TimedOut, NetworkError)):
        return HTTPException(
            status_code=502, detail=f"Telegram is unreachable: {error.message}"
        )

    return HTTPException(status_code=502, detail=f"Telegram error: {error.message}")


async def send_text_message(
    db: AsyncSession,
    access: Access,
    chat_id: int,
    is_forum: bool,
    body: SendMessageRequest,
) -> Dict[str, Any]:
    """Send ``body`` to the chat and return the stored message (``MessageDto`` + ``bot_ids``)."""
    candidates = await candidate_bots(db, access, chat_id)
    if body.bot_id is not None:
        if body.bot_id not in candidates:
            raise HTTPException(
                status_code=403,
                detail="This bot cannot send to the chat (not linked to you as owner, or it has not seen the chat)",
            )
        candidates = [body.bot_id]

    if not candidates:
        raise HTTPException(
            status_code=403,
            detail="None of your bots may send to this chat (only bot owners can send)",
        )

    params: Dict[str, Any] = {
        "chat_id": chat_id,
        "text": body.text,
        "disable_notification": body.disable_notification,
    }
    if body.parse_mode:
        params["parse_mode"] = body.parse_mode
    if body.disable_link_preview:
        params["link_preview_options"] = LinkPreviewOptions(is_disabled=True)
    if body.reply_to_message_id is not None:
        params["reply_parameters"] = ReplyParameters(
            message_id=body.reply_to_message_id, allow_sending_without_reply=True
        )
    if is_forum and body.message_thread_id and body.message_thread_id != 1:
        params["message_thread_id"] = body.message_thread_id

    tokens = {
        int(bot_id): token
        for bot_id, token in (
            await db.execute(select(Bot.id, Bot.token).where(Bot.id.in_(candidates)))
        ).all()
    }

    sent: Optional[Message] = None
    sent_by = 0
    failure: Optional[HTTPException] = None
    for bot_id in candidates:
        token = tokens.get(bot_id)
        if token is None:
            continue

        try:
            sent = await get_telegram_bot_from_encrypted(bot_id, token).send_message(
                **params
            )
            sent_by = bot_id
            break
        except TelegramError as error:
            logger.warning(
                "Bot %s could not send to chat %s: %s", bot_id, chat_id, error
            )
            failure = _http_error(error)
            if not _cannot_write_here(error):
                break

    if sent is None:
        raise failure or HTTPException(
            status_code=403, detail="No bot could send the message"
        )

    try:
        await log_object(db, sent, sent_by)
        await db.commit()
    except Exception:
        logger.exception(
            "Failed to log the message sent by bot %s to chat %s", sent_by, chat_id
        )
        await db.rollback()
        return _unlogged_message(sent, sent_by)

    row, bot_ids = await _load_sent(db, access, chat_id, sent.message_id)
    if row is None:
        return _unlogged_message(sent, sent_by)

    data = serialize_message(row)
    data["bot_ids"] = bot_ids

    return data


async def _load_sent(
    db: AsyncSession, access: Access, chat_id: int, message_id: int
) -> Tuple[Optional[TelegramMessage], List[int]]:
    tm = TelegramMessage
    row = (
        await db.execute(
            select(tm)
            .where(tm.chat_id == chat_id, tm.id == message_id)
            .options(*get_message_options())
        )
    ).scalar_one_or_none()
    if row is None:
        return None, []

    return row, (await attach_bot_ids(db, access, chat_id, [message_id])).get(
        message_id, []
    )


def _unlogged_message(sent: Message, bot_id: int) -> Dict[str, Any]:
    """Fallback when the database write failed: what Telegram returned (the send succeeded)."""
    data: Dict[str, Any] = sent.to_dict()
    data.pop("chat", None)
    data.setdefault("message_type", "text")
    data["bot_ids"] = [bot_id]

    return data
