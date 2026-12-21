"""Esquemas de conversaciones (threads)."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator


class ThreadCreate(BaseModel):
    title: str | None = Field(default=None, max_length=120, examples=["Licitación ANSES - mesa de ayuda"])

    @field_validator("title")
    @classmethod
    def _strip(cls, v: str | None) -> str | None:
        return v.strip() or None if v else None


class ThreadOut(BaseModel):
    thread_id: str = Field(examples=["thr_01JF8Z6Q3K2M4N5P6R7S8T9V0W"])
    title: str | None = None
    created_at: datetime
    updated_at: datetime
    run_count: int = 0
    last_status: str | None = None
    licitacion_ids: list[str] = Field(
        default_factory=list, description="Pliegos analizados en la conversación (los acotados y los citados)."
    )
    first_message: str | None = Field(default=None, description="Primera pregunta (nombra la conversación).")


class ThreadList(BaseModel):
    items: list[ThreadOut]
    total: int


class ChatMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str
    run_id: str | None = None
    created_at: datetime | None = None


class ThreadHistory(BaseModel):
    """Historial reconstruido desde el checkpointer (sobrevive a reinicios)."""

    thread: ThreadOut
    messages: list[ChatMessage]
