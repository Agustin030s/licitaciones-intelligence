"""Runs: encolar (202), consultar, seguir en vivo (SSE), aprobar y cancelar."""

from __future__ import annotations

from collections.abc import AsyncIterable, AsyncIterator
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Request, Response, status
from fastapi.sse import EventSourceResponse, ServerSentEvent

from backend.app.deps import (
    ServiceDep,
    SettingsDep,
    fault_injection,
    rate_limit_runs,
    request_id,
    require_approval_key,
)
from backend.app.schemas.common import problem_responses
from backend.app.schemas.runs import ApprovalRequest, RunAccepted, RunCreate, RunOut
from backend.app.serializers import run_accepted, run_out
from backend.domain.runs import ApprovalDecision, FaultKind, RunEvent

router = APIRouter(tags=["runs"])

# Una Idempotency-Key razonable: un UUID, un hash o un id de cliente.
IDEMPOTENCY_PATTERN = r"^[A-Za-z0-9._:\-]{8,128}$"


@router.post(
    "/threads/{thread_id}/runs",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Hacer una pregunta (encola un run)",
    responses=problem_responses(404, 409, 422, 429),
    dependencies=[Depends(rate_limit_runs)],
)
async def create_run(
    thread_id: str,
    body: RunCreate,
    request: Request,
    response: Response,
    service: ServiceDep,
    settings: SettingsDep,
    fault: Annotated[FaultKind | None, Depends(fault_injection)],
    idempotency_key: Annotated[
        str | None,
        Header(
            alias="Idempotency-Key",
            pattern=IDEMPOTENCY_PATTERN,
            description="Si el cliente reintenta con la misma key, recibe el MISMO run (no se duplica).",
        ),
    ] = None,
) -> RunAccepted:
    """Responde 202 al instante con el `run_id`: el grafo corre en un worker. El resultado
    llega por `GET /runs/{id}/stream` (SSE) o por `GET /runs/{id}`."""
    run, creado = await service.create_run(
        thread_id,
        body.message,
        licitacion_id=body.licitacion_id,
        as_of_date=body.as_of_date,
        idempotency_key=idempotency_key,
        request_id=request_id(request),
        fault=fault,
    )
    response.headers["Location"] = f"{settings.api_prefix}/runs/{run.run_id}"
    return run_accepted(run, settings.api_prefix, replay=not creado)


@router.get("/runs/{run_id}", summary="Estado y resultado de un run", responses=problem_responses(404))
async def get_run(run_id: str, service: ServiceDep) -> RunOut:
    """Estado, respuesta, artefactos, error, uso de tokens y costo (real y estimado)."""
    return run_out(await service.get_run(run_id))


async def _event_source(
    run_id: str,
    service: ServiceDep,
    last_event_id: Annotated[
        str | None,
        Header(alias="Last-Event-ID", description="Reconexión: se retoma DESPUÉS de este evento."),
    ] = None,
) -> AsyncIterator[RunEvent | None]:
    # Dependencia y no cuerpo del endpoint: valida el run y el Last-Event-ID ANTES de enviar
    # la cabecera 200. Una vez que empezó el stream, ya no se puede responder 404 ni 400.
    return await service.events(run_id, last_event_id)


@router.get(
    "/runs/{run_id}/stream",
    response_class=EventSourceResponse,
    summary="Eventos del run en vivo (SSE)",
    responses=problem_responses(400, 404),
)
async def stream_run(
    eventos: Annotated[AsyncIterator[RunEvent | None], Depends(_event_source)],
) -> AsyncIterable[ServerSentEvent]:
    """`text/event-stream` con los eventos tipados del run: run.started, agent.started,
    agent.finished, tool.called, tool.result, token, citation, hitl.required, run.completed
    y run.failed. Cada evento trae `id:`: al reconectar, el navegador lo manda como
    `Last-Event-ID` y no se pierde nada. Heartbeat (comentario) cada SSE_HEARTBEAT_S."""
    async for evento in eventos:
        if evento is None:
            yield ServerSentEvent(comment="heartbeat")
        else:
            yield ServerSentEvent(raw_data=evento.model_dump_json(), event=evento.type, id=evento.id)


@router.post(
    "/runs/{run_id}/approval",
    summary="Aprobar o rechazar (HITL)",
    responses=problem_responses(401, 404, 409, 422),
    dependencies=[Depends(require_approval_key)],
)
async def approve_run(run_id: str, body: ApprovalRequest, service: ServiceDep) -> RunOut:
    """Responde la pausa del run (presupuesto o registro de la oportunidad). Requiere el
    header `X-Approval-Key`. 409 si el run no está esperando aprobación."""
    decision = ApprovalDecision(
        approved=body.approved, approver=body.approver, comment=body.comment, responsable=body.responsable
    )
    return run_out(await service.approve(run_id, decision))


@router.post("/runs/{run_id}/cancel", summary="Cancelar un run", responses=problem_responses(404, 409))
async def cancel_run(run_id: str, service: ServiceDep) -> RunOut:
    """PENDING, RUNNING o AWAITING_APPROVAL -> CANCELLED. Si un worker lo está ejecutando,
    corta en el próximo paso del grafo."""
    return run_out(await service.cancel(run_id))
