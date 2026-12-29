import mimetypes
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import require_authorization
from app.core.limiter import configured, limiter, user_or_ip_key
from app.core.logger import logger
from app.db.session import get_db
from app.schemas.auth import AuthorizedUser
from app.schemas.telegram.file import FileInfoResponse
from app.services.telegram.bots import (
    get_file_and_bot_token,
    get_telegram_bot_from_encrypted,
)

router = APIRouter(prefix="/files", tags=["telegram-files"])

common_responses: dict[int | str, dict[str, Any]] = {
    502: {
        "description": "Telegram API Error",
        "content": {"application/json": {"example": {"detail": "Telegram API Error"}}},
    },
    404: {
        "description": "File not found",
        "content": {"application/json": {"example": {"detail": "File not found"}}},
    },
    403: {
        "description": "Forbidden",
        "content": {"application/json": {"example": {"detail": "Forbidden"}}},
    },
    401: {
        "description": "Unauthorized",
        "content": {"application/json": {"example": {"detail": "Invalid token"}}},
    },
}


@router.get(
    "/{file_unique_id}",
    responses=common_responses,
)
@limiter.limit(configured("RATE_LIMIT_FILES"), key_func=user_or_ip_key)
async def get_file(
    file_unique_id: str,
    request: Request,
    response: Response,
    bot_id: int | None = Query(None, description="Bot ID to fetch file"),
    current_user: AuthorizedUser = Depends(require_authorization),
    db: AsyncSession = Depends(get_db),
) -> Response:
    bot_file, token = await get_file_and_bot_token(
        db, file_unique_id, current_user, bot_id, preload_file=True
    )
    telegram_bot = get_telegram_bot_from_encrypted(bot_file.bot_id, token)

    try:
        file = await telegram_bot.get_file(bot_file.file_id)
    except Exception as e:
        logger.exception("Failed to get file %s", file_unique_id)
        raise HTTPException(status_code=502, detail="Telegram API error") from e

    file_bytes = await file.download_as_bytearray()
    # Photos and stickers carry no mime type in the Bot API: take it from Telegram's file path.
    media_type = (
        bot_file.file.mime_type
        or mimetypes.guess_type(file.file_path or "")[0]
        or "application/octet-stream"
    )

    return Response(
        content=bytes(file_bytes),
        media_type=media_type,
        # file_unique_id identifies the content for good.
        headers={"Cache-Control": "private, max-age=31536000, immutable"},
    )


@router.get(
    "/{file_unique_id}/info",
    responses=common_responses,
    response_model=FileInfoResponse,
)
@limiter.limit(configured("RATE_LIMIT_FILES"), key_func=user_or_ip_key)
async def get_file_info(
    file_unique_id: str,
    request: Request,
    response: Response,
    bot_id: int | None = Query(None, description="Bot ID to fetch file"),
    current_user: AuthorizedUser = Depends(require_authorization),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    bot_file, _ = await get_file_and_bot_token(
        db, file_unique_id, current_user, bot_id, preload_file=True
    )
    file_info = bot_file.file.to_dict()

    return file_info
