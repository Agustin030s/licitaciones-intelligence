"""Conversaciones: crear, listar y ver el historial (leído del checkpointer)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Query, status

from backend.app.deps import ServiceDep
from backend.app.schemas.common import problem_responses
from backend.app.schemas.runs import RunList
from backend.app.schemas.threads import ChatMessage, ThreadCreate, ThreadHistory, ThreadList, ThreadOut
from backend.app.serializers import run_out, thread_out

router = APIRouter(prefix="/threads", tags=["threads"])


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    summary="Crear una conversación",
    responses=problem_responses(422),
)
async def create_thread(service: ServiceDep, body: ThreadCreate | None = None) -> ThreadOut:
    """Crea una conversación vacía. Su `thread_id` es también el id del checkpoint del grafo."""
    thread = await service.create_thread(body.title if body else None)
    return thread_out(thread)


@router.get("", summary="Listar conversaciones")
async def list_threads(
    service: ServiceDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ThreadList:
    """Conversaciones, de la más reciente a la más antigua."""
    threads, total = await service.list_threads(limit=limit, offset=offset)
    return ThreadList(items=[thread_out(t) for t in threads], total=total)


@router.get("/{thread_id}", summary="Historial de una conversación", responses=problem_responses(404))
async def get_thread(thread_id: str, service: ServiceDep) -> ThreadHistory:
    """Mensajes del usuario y respuestas finales, leídos del CHECKPOINT: sobreviven a un
    reinicio del servidor."""
    thread, mensajes = await service.thread_history(thread_id)
    return ThreadHistory(thread=thread_out(thread), messages=[ChatMessage.model_validate(m) for m in mensajes])


@router.get("/{thread_id}/runs", summary="Runs de una conversación", responses=problem_responses(404))
async def list_thread_runs(thread_id: str, service: ServiceDep) -> RunList:
    runs = await service.thread_runs(thread_id)
    return RunList(items=[run_out(r) for r in runs], total=len(runs))
