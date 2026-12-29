from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator


class ReadRequest(BaseModel):
    message_thread_id: int | None = None
    message_id: int | None = None


class ChatPreferencesRequest(BaseModel):
    """Only the given fields change."""

    pinned: bool | None = None
    archived: bool | None = None

    @model_validator(mode="after")
    def _something_to_change(self) -> "ChatPreferencesRequest":
        if self.pinned is None and self.archived is None:
            raise ValueError("Give pinned and/or archived")

        return self


class MarkChatsReadRequest(BaseModel):
    chat_ids: list[int] = Field(min_length=1, max_length=200)


class SendMessageRequest(BaseModel):
    text: str = Field(min_length=1, max_length=4096)
    bot_id: int | None = None
    reply_to_message_id: int | None = Field(default=None, ge=1)
    message_thread_id: int | None = Field(default=None, ge=1)
    parse_mode: Literal["HTML", "MarkdownV2"] | None = None
    disable_notification: bool = False
    disable_link_preview: bool = False

    @field_validator("text")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Message text must not be empty")

        return value
