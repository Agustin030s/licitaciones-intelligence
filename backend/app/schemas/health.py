"""Esquemas de /health y /ready."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

ComponentStatus = Literal["up", "down", "degraded", "disabled"]


class ComponentHealth(BaseModel):
    status: ComponentStatus
    detail: str | None = None
    latency_ms: float | None = None


class HealthOut(BaseModel):
    status: Literal["ok", "degraded", "down"]
    version: str
    components: dict[str, ComponentHealth] = Field(
        description="redis, redis_modules, checkpointer, vector_store, phoenix, workers"
    )


class ReadyOut(BaseModel):
    ready: bool
    missing: list[str] = Field(default_factory=list)
