"""Runs: máquina de estados, uso/costo y eventos tipados del stream.

La máquina de estados es la ÚNICA fuente de verdad sobre qué transición es
válida: la consultan el job store (escrituras atómicas), el worker y la API
(p. ej. 409 al aprobar un run que no espera aprobación).

    PENDING → RUNNING → (AWAITING_APPROVAL → RUNNING) → DONE | FAILED | REJECTED | CANCELLED
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, TypeAdapter


def utcnow() -> datetime:
    return datetime.now(UTC)


class RunStatus(StrEnum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    DONE = "DONE"
    FAILED = "FAILED"
    REJECTED = "REJECTED"
    CANCELLED = "CANCELLED"

    @property
    def is_terminal(self) -> bool:
        return self in TERMINAL_STATUSES


TERMINAL_STATUSES: frozenset[RunStatus] = frozenset(
    {RunStatus.DONE, RunStatus.FAILED, RunStatus.REJECTED, RunStatus.CANCELLED}
)

ALLOWED_TRANSITIONS: dict[RunStatus, frozenset[RunStatus]] = {
    # PENDING -> FAILED: el worker no pudo ni empezar (p. ej. el thread no existe).
    RunStatus.PENDING: frozenset({RunStatus.RUNNING, RunStatus.CANCELLED, RunStatus.FAILED}),
    # RUNNING -> PENDING: recuperación al arrancar (el worker murió en mitad del run).
    # RUNNING -> REJECTED: el rechazo lo aplica el grafo al REANUDAR (AWAITING -> PENDING -> RUNNING).
    RunStatus.RUNNING: frozenset(
        {
            RunStatus.AWAITING_APPROVAL,
            RunStatus.DONE,
            RunStatus.FAILED,
            RunStatus.REJECTED,
            RunStatus.CANCELLED,
            RunStatus.PENDING,
        }
    ),
    # AWAITING_APPROVAL -> PENDING: aprobado, se reencola para que un worker lo reanude.
    RunStatus.AWAITING_APPROVAL: frozenset(
        {RunStatus.PENDING, RunStatus.REJECTED, RunStatus.CANCELLED, RunStatus.FAILED}
    ),
    RunStatus.DONE: frozenset(),
    RunStatus.FAILED: frozenset(),
    RunStatus.REJECTED: frozenset(),
    RunStatus.CANCELLED: frozenset(),
}


def can_transition(actual: RunStatus, nuevo: RunStatus) -> bool:
    return nuevo in ALLOWED_TRANSITIONS[actual]


# ---------------------------------------------------------------------------
# Uso y errores
# ---------------------------------------------------------------------------
class ModelUsage(BaseModel):
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float | None = None


class Usage(BaseModel):
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    by_model: dict[str, ModelUsage] = Field(default_factory=dict)
    llm_calls: int = 0


class ErrorInfo(BaseModel):
    type: str = Field(description="Código estable del error, p. ej. 'vector_store_error'.")
    message: str


class ApprovalDecision(BaseModel):
    approved: bool
    approver: str
    comment: str | None = None
    # Qué se aprobó ("presupuesto" o "accion"): lo completa el servicio desde la pausa pendiente.
    fase: str | None = None
    # Dueño de la oportunidad en el CRM si se aprueba registrarla. Vacío = quien aprueba.
    responsable: str | None = None
    decided_at: datetime = Field(default_factory=utcnow)


# ---------------------------------------------------------------------------
# Eventos del stream (unión discriminada por `type`)
# ---------------------------------------------------------------------------
class _EventBase(BaseModel):
    run_id: str
    ts: datetime = Field(default_factory=utcnow)
    # ID de la entrada en el Redis Stream; se completa al leer (es el `id:` del SSE).
    id: str | None = None


class RunStarted(_EventBase):
    type: Literal["run.started"] = "run.started"
    thread_id: str
    resumed: bool = False


class AgentStarted(_EventBase):
    type: Literal["agent.started"] = "agent.started"
    agent: str
    instruction: str | None = None


class AgentFinished(_EventBase):
    type: Literal["agent.finished"] = "agent.finished"
    agent: str
    duration_ms: int
    summary: str = ""


class ToolCalled(_EventBase):
    type: Literal["tool.called"] = "tool.called"
    agent: str
    tool: str
    args: dict[str, Any] = Field(default_factory=dict)


class ToolResult(_EventBase):
    type: Literal["tool.result"] = "tool.result"
    agent: str
    tool: str
    ok: bool
    summary: str = ""
    duration_ms: int | None = None


class TokenDelta(_EventBase):
    type: Literal["token"] = "token"
    text: str


class CitationFound(_EventBase):
    type: Literal["citation"] = "citation"
    doc_id: str
    page: int
    snippet: str = ""


class HitlRequired(_EventBase):
    type: Literal["hitl.required"] = "hitl.required"
    action: str
    reason: str
    estimated_cost_usd: float | None = None
    payload: dict[str, Any] = Field(default_factory=dict)


class RunCompleted(_EventBase):
    type: Literal["run.completed"] = "run.completed"
    status: RunStatus
    final_answer: str | None = None
    usage: Usage = Field(default_factory=Usage)


class RunFailed(_EventBase):
    type: Literal["run.failed"] = "run.failed"
    error: ErrorInfo


RunEvent = Annotated[
    RunStarted
    | AgentStarted
    | AgentFinished
    | ToolCalled
    | ToolResult
    | TokenDelta
    | CitationFound
    | HitlRequired
    | RunCompleted
    | RunFailed,
    Field(discriminator="type"),
]
RUN_EVENT_ADAPTER: TypeAdapter[RunEvent] = TypeAdapter(RunEvent)

# Eventos tras los cuales el SSE se cierra: el run no va a emitir nada más.
CLOSING_EVENT_TYPES: frozenset[str] = frozenset({"run.completed", "run.failed"})


def parse_event(data: str | bytes | dict[str, Any]) -> RunEvent:
    """Reconstruye un evento desde JSON o dict, validando el tipo concreto por su `type`."""
    if isinstance(data, dict):
        return RUN_EVENT_ADAPTER.validate_python(data)
    return RUN_EVENT_ADAPTER.validate_json(data)


FaultKind = Literal["vector_store"]


# ---------------------------------------------------------------------------
# Registro de un run (lo que guarda el job store y devuelve GET /runs/{id})
# ---------------------------------------------------------------------------
class RunRecord(BaseModel):
    run_id: str
    thread_id: str
    status: RunStatus = RunStatus.PENDING
    message: str
    licitacion_id: str | None = None
    # Fecha de referencia del análisis (None = hoy). Ver ADR 0010.
    as_of_date: date | None = None
    idempotency_key: str | None = None
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)
    started_at: datetime | None = None
    finished_at: datetime | None = None
    attempts: int = 0
    final_answer: str | None = None
    result: dict[str, Any] | None = None
    error: ErrorInfo | None = None
    usage: Usage = Field(default_factory=Usage)
    # Valor del interrupt pendiente (qué se aprueba, por qué, costo) + su interrupt_id.
    pending_action: dict[str, Any] | None = None
    approvals: list[ApprovalDecision] = Field(default_factory=list)
    # Decisión registrada por POST /approval que el worker todavía no aplicó (Command(resume=...)).
    resume_decision: ApprovalDecision | None = None
    # Costo ESTIMADO antes de ejecutar (el que decide el HITL de presupuesto); `usage` es el real.
    estimated_cost_usd: float | None = None
    request_id: str | None = Field(default=None, description="X-Request-ID del POST que creó el run.")
    trace_id: str | None = None
    # Falla inyectada a pedido (solo con ENABLE_FAULT_INJECTION=true): la usa el smoke test.
    fault: FaultKind | None = None


class ThreadRecord(BaseModel):
    """Una conversación. Su historial vive en el checkpointer (thread_id = id del checkpoint)."""

    thread_id: str
    title: str | None = None
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)
    run_count: int = 0
    last_status: RunStatus | None = None
    # Pliegos acotados o citados en la conversación (un SET aparte en Redis: SADD sin leer antes).
    licitacion_ids: list[str] = Field(default_factory=list)
    # La primera pregunta: nombra la conversación cuando no hay una licitación que la nombre.
    first_message: str | None = None
    # Un solo run activo por thread: dos runs a la vez escribirían el mismo checkpoint.
    active_run_id: str | None = None
