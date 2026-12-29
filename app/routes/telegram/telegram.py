from fastapi import APIRouter

from app.routes.telegram import bots, chats, files, folders, users

router = APIRouter(prefix="/telegram")

router.include_router(chats.router)
router.include_router(folders.router)
router.include_router(files.router)
router.include_router(bots.router)
router.include_router(users.router)
