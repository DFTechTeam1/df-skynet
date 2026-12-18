import json
import re
from pydantic import BaseModel, Field, field_validator, model_validator
from schemas.payload.base import Attachment
from uuid import UUID
from typing import Any
from static.variables.chat_assistant import CHAT_CONTENT_MAX_CHARS, CHAT_PARAMS_MAX_CHARS


class ChatMessagePayload(BaseModel):
    content: str = Field(..., min_length=1, max_length=CHAT_CONTENT_MAX_CHARS)
    attachments: list[Attachment] = Field(default_factory=list)
    params: dict[str, Any] = Field({})

    @field_validator("content")
    @classmethod
    def content_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("content must not be blank")
        return value

    @field_validator("params")
    @classmethod
    def params_not_too_large(cls, value: dict[str, Any]) -> dict[str, Any]:
        if len(json.dumps(value, ensure_ascii=False, default=str)) > CHAT_PARAMS_MAX_CHARS:
            raise ValueError(f"params must be at most {CHAT_PARAMS_MAX_CHARS} characters as JSON")
        return value

    @model_validator(mode="after")
    def dedupe_attachments(self):
        by_type = {}
        for a in self.attachments:
            by_type.setdefault(a.type, {}).setdefault(a.file_uid, a)
        self.attachments = [a for group in by_type.values() for a in group.values()]
        return self

    @model_validator(mode="after")
    def tag_attachments(self):
        """Every attached file named in the text becomes `<refer to {uid}>`, so the stored text always has one pattern."""
        for a in self.attachments:
            uid = str(a.file_uid)
            self.content = re.sub(
                rf"(?<!<refer to ){re.escape(uid)}(?!>)", f"<refer to {uid}>", self.content, flags=re.IGNORECASE
            )
        return self


class CreateNewSessionPayload(ChatMessagePayload):
    menu_uid: UUID = Field(...)


class ContinueSessionPayload(ChatMessagePayload):
    generate_prompt: bool = Field(
        default=False, description="Set to true when the user says yes to writing the prompt now."
    )


class UpdateSessionPayload(BaseModel):
    topic: str = Field(..., min_length=1, max_length=255)

    @field_validator("topic", mode="before")
    @classmethod
    def collapse_whitespace(cls, value: Any) -> Any:
        """Newlines and repeated spaces become one space; a blank topic is left empty and fails `min_length`."""
        return " ".join(value.split()) if isinstance(value, str) else value


class ChatReportPayload(BaseModel):
    year: int = Field(..., ge=2000, le=2100)
    month: int = Field(..., ge=1, le=12)
