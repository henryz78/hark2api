"""Request bodies accepted by the API."""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field, model_validator


class ChatMessage(BaseModel):
    role: str
    content: Any = None


class ChatRequest(BaseModel):
    model: str = "hark"
    messages: list[ChatMessage] = Field(min_length=1)
    stream: bool = False
    timeout: int | None = Field(default=None, ge=1, le=900)


class ResponsesRequest(BaseModel):
    model: str = "hark"
    input: Any = ""
    instructions: str | None = None
    stream: bool = False
    timeout: int | None = Field(default=None, ge=1, le=900)


class ImageRequest(BaseModel):
    prompt: str = Field(min_length=1)
    model: str = "hark-image"
    n: int = Field(default=1, ge=1, le=10)
    response_format: str = "url"
    timeout: int | None = Field(default=None, ge=1, le=900)
    async_: bool = False

    @model_validator(mode="before")
    @classmethod
    def accept_async_alias(cls, value: Any):
        if isinstance(value, dict) and "async" in value and "async_" not in value:
            value = dict(value)
            value["async_"] = value.pop("async")
        return value


class AccountCreateRequest(BaseModel):
    label: str = ""
    cookie_header: str = Field(min_length=1)


class AccountPatchRequest(BaseModel):
    label: str | None = None
    cookie_header: str | None = None
    enabled: bool | None = None


class MediaCleanupRequest(BaseModel):
    max_age_seconds: int = Field(default=7 * 86400, ge=1)
    dry_run: bool = False
