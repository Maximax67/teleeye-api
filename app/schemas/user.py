from pydantic import BaseModel, ConfigDict

from app.core.enums import UserRole


class UserResponse(BaseModel):
    id: int
    email: str
    username: str
    is_banned: bool
    email_verified: bool
    role: UserRole

    model_config = ConfigDict(from_attributes=True)


class UserUpdateRequest(BaseModel):
    email: str | None = None
    username: str | None = None
    is_banned: bool | None = None
    email_verified: bool | None = None
    role: UserRole | None = None
