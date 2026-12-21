"""Esquemas de runs: crear, consultar, aprobar."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from pydantic import BaseModel, Field, field_validator

from backend.domain.licitacion import DOC_ID_PATTERN
from backend.domain.runs import ApprovalDecision, ErrorInfo, RunStatus, Usage

MAX_MESSAGE_CHARS = 4000


class RunCreate(BaseModel):
    """Una pregunta del usuario. La conversación (thread) la da la URL."""

    message: str = Field(
        min_length=3,
        max_length=MAX_MESSAGE_CHARS,
        examples=["¿Nos conviene presentarnos a la licitación pliego-anses-2026-001? ¿Cumplimos los requisitos?"],
    )
    licitacion_id: str | None = Field(
        default=None,
        pattern=DOC_ID_PATTERN,
        description="Acota el análisis a un pliego indexado (ver GET /documents).",
        examples=["pliego-anses-2026-001"],
    )
    as_of_date: date | None = Field(
        default=None,
        description="Fecha de referencia del análisis (por defecto, hoy). Los plazos se miden contra ella: "
        "con una fecha anterior a la apertura se analiza un proceso ya cerrado como si estuviera abierto. "
        "Si la apertura es anterior a esta fecha, el análisis es retrospectivo.",
        examples=["2025-08-05"],
    )

    @field_validator("message")
    @classmethod
    def _limpiar(cls, v: str) -> str:
        limpio = " ".join(v.split())
        if len(limpio) < 3:
            raise ValueError("El mensaje está vacío.")
        return limpio


class RunLinks(BaseModel):
    self: str
    stream: str
    approval: str
    cancel: str


class RunAccepted(BaseModel):
    """Respuesta 202: el run quedó encolado; el resultado llega por SSE o por GET."""

    run_id: str = Field(examples=["run_01JF8Z7A1B2C3D4E5F6G7H8J9K"])
    thread_id: str
    status: RunStatus = RunStatus.PENDING
    links: RunLinks
    idempotent_replay: bool = Field(default=False, description="True si la Idempotency-Key ya existía.")


class RunOut(BaseModel):
    run_id: str
    thread_id: str
    status: RunStatus
    message: str
    licitacion_id: str | None = None
    as_of_date: date | None = Field(default=None, description="Fecha de referencia del análisis (None = hoy).")
    created_at: datetime
    updated_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    final_answer: str | None = None
    result: dict[str, Any] | None = Field(default=None, description="Artefactos: requisitos, elegibilidad, cálculos.")
    error: ErrorInfo | None = None
    usage: Usage
    pending_action: dict[str, Any] | None = Field(
        default=None, description="Con AWAITING_APPROVAL: qué se aprueba, por qué y el costo estimado."
    )
    approvals: list[ApprovalDecision] = Field(default_factory=list)
    estimated_cost_usd: float | None = Field(default=None, description="Costo estimado ANTES de ejecutar (HITL).")
    attempts: int = 0
    request_id: str | None = None
    trace_id: str | None = Field(default=None, description="ID de la traza en Phoenix.")


class ApprovalRequest(BaseModel):
    approved: bool
    approver: str = Field(min_length=2, max_length=80, examples=["maria.gomez"])
    comment: str | None = Field(default=None, max_length=500, examples=["OK, avanzar con la oportunidad."])
    responsable: str | None = Field(
        default=None,
        max_length=80,
        description="Dueño de la oportunidad en el CRM (solo al aprobar su registro). Vacío = quien aprueba.",
        examples=["juan.diaz"],
    )

    @field_validator("approver")
    @classmethod
    def _approver(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("approver no puede estar vacío.")
        return v.strip()

    @field_validator("responsable")
    @classmethod
    def _responsable(cls, v: str | None) -> str | None:
        return v.strip() or None if v else None


class RunList(BaseModel):
    items: list[RunOut]
    total: int
