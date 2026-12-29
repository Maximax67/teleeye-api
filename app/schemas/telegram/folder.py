from pydantic import BaseModel, Field, field_validator

from app.db.models.telegram.chat_folder import FOLDER_NAME_MAX

# bounds the request size only; the real (configurable) limit is checked in the service
_MAX_IDS = 1000


def _clean_name(value: str) -> str:
    value = value.strip()
    if not value:
        raise ValueError("Folder name must not be empty")
    if len(value) > FOLDER_NAME_MAX:
        raise ValueError(f"Folder name can be at most {FOLDER_NAME_MAX} characters")

    return value


class FolderCreateRequest(BaseModel):
    name: str
    chat_ids: list[int] = Field(default_factory=list, max_length=_MAX_IDS)

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        return _clean_name(value)


class FolderUpdateRequest(BaseModel):
    """Only the given fields change; ``chat_ids`` replaces the folder's chats."""

    name: str | None = None
    chat_ids: list[int] | None = Field(default=None, max_length=_MAX_IDS)

    @field_validator("name")
    @classmethod
    def _name(cls, value: str | None) -> str | None:
        return None if value is None else _clean_name(value)


class FolderOrderRequest(BaseModel):
    ids: list[int] = Field(max_length=_MAX_IDS)
