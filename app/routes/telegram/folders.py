from typing import Any

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import require_authorization
from app.core.limiter import configured, limiter, user_or_ip_key
from app.core.settings import settings
from app.db.session import get_db
from app.schemas.auth import AuthorizedUser
from app.schemas.telegram.folder import (
    FolderCreateRequest,
    FolderOrderRequest,
    FolderUpdateRequest,
)
from app.services.telegram.access import build_access
from app.services.telegram.organizer import (
    add_chat,
    create_folder,
    delete_folder,
    list_folders,
    remove_chat,
    reorder_folders,
    update_folder,
)

router = APIRouter(prefix="/folders", tags=["telegram-folders"])

read_limit = limiter.limit(configured("RATE_LIMIT_READ"), key_func=user_or_ip_key)


async def _all_folders(db: AsyncSession, user: AuthorizedUser) -> dict[str, Any]:
    access = await build_access(db, user)

    return {
        "folders": await list_folders(db, access),
        "max_folders": settings.MAX_USER_FOLDERS,
        "max_chats": settings.MAX_FOLDER_CHATS,
    }


@router.get("", response_model=dict[str, Any])
@read_limit
async def get_folders(
    request: Request,
    response: Response,
    current_user: AuthorizedUser = Depends(require_authorization),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """The caller's folders in their order, each with the ids of its chats."""
    return await _all_folders(db, current_user)


@router.post("", status_code=201, response_model=dict[str, Any])
@read_limit
async def post_folder(
    payload: FolderCreateRequest,
    request: Request,
    response: Response,
    current_user: AuthorizedUser = Depends(require_authorization),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    access = await build_access(db, current_user)

    return await create_folder(db, access, payload.name, payload.chat_ids)


@router.put("/order", response_model=dict[str, Any])
@read_limit
async def put_folder_order(
    payload: FolderOrderRequest,
    request: Request,
    response: Response,
    current_user: AuthorizedUser = Depends(require_authorization),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    access = await build_access(db, current_user)
    await reorder_folders(db, access, payload.ids)

    return await _all_folders(db, current_user)


@router.patch("/{folder_id}", response_model=dict[str, Any])
@read_limit
async def patch_folder(
    folder_id: int,
    payload: FolderUpdateRequest,
    request: Request,
    response: Response,
    current_user: AuthorizedUser = Depends(require_authorization),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    access = await build_access(db, current_user)

    return await update_folder(db, access, folder_id, payload.name, payload.chat_ids)


@router.delete("/{folder_id}", status_code=204)
@read_limit
async def remove_folder(
    folder_id: int,
    request: Request,
    response: Response,
    current_user: AuthorizedUser = Depends(require_authorization),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Deletes the folder only; its chats are untouched."""
    access = await build_access(db, current_user)
    await delete_folder(db, access, folder_id)

    return Response(status_code=204)


@router.put("/{folder_id}/chats/{chat_id}", response_model=dict[str, Any])
@read_limit
async def put_folder_chat(
    folder_id: int,
    chat_id: int,
    request: Request,
    response: Response,
    current_user: AuthorizedUser = Depends(require_authorization),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    access = await build_access(db, current_user)

    return await add_chat(db, access, folder_id, chat_id)


@router.delete("/{folder_id}/chats/{chat_id}", response_model=dict[str, Any])
@read_limit
async def delete_folder_chat(
    folder_id: int,
    chat_id: int,
    request: Request,
    response: Response,
    current_user: AuthorizedUser = Depends(require_authorization),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    access = await build_access(db, current_user)

    return await remove_chat(db, access, folder_id, chat_id)
