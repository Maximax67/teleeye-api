from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator


class ReadRequest(BaseModel):
    message_thread_id: Optional[int] = None
    message_id: Optional[int] = None


class SendMessageRequest(BaseModel):
    text: str = Field(min_length=1, max_length=4096)
    bot_id: Optional[int] = None
    reply_to_message_id: Optional[int] = Field(default=None, ge=1)
    message_thread_id: Optional[int] = Field(default=None, ge=1)
    parse_mode: Optional[Literal["HTML", "MarkdownV2"]] = None
    disable_notification: bool = False
    disable_link_preview: bool = False

    @field_validator("text")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Message text must not be empty")

        return value
