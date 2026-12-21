"""Casos de uso de la API: lo ÚNICO que llaman los routers.

La API no conoce LangGraph ni Redis: crea threads y runs, consulta, aprueba,
cancela y se suscribe a eventos a través de este servicio. Las reglas (qué
transición es válida, a quién corresponde una aprobación) viven acá y en el
dominio, no en los endpoints.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from datetime import date
from pathlib import Path
from typing import Any

from backend.core.errors import ConflictError, NotFoundError
from backend.domain.runs import (
    TERMINAL_STATUSES,
    ApprovalDecision,
    ErrorInfo,
    FaultKind,
    RunCompleted,
    RunEvent,
    RunFailed,
    RunRecord,
    RunStatus,
    ThreadRecord,
)
from backend.rag.models import DocumentInfo, PliegoMetadata
from backend.services.event_bus import validate_event_id
from backend.services.runtime import Runtime

logger = logging.getLogger(__name__)


class RunService:
    def __init__(self, runtime: Runtime) -> None:
        self.rt = runtime
        self.store = runtime.store
        self.bus = runtime.bus

    # --- threads -------------------------------------------------------------
    async def create_thread(self, title: str | None = None) -> ThreadRecord:
        return await self.store.create_thread(title)

    async def list_threads(self, *, limit: int, offset: int) -> tuple[list[ThreadRecord], int]:
        return await self.store.list_threads(limit=limit, offset=offset)

    async def get_thread(self, thread_id: str) -> ThreadRecord:
        return await self.store.get_thread(thread_id)

    async def thread_history(self, thread_id: str) -> tuple[ThreadRecord, list[dict[str, Any]]]:
        """Historial del chat desde el checkpoint, con el run de cada respuesta cuando se conoce."""
        thread = await self.store.get_thread(thread_id)
        mensajes = await self.rt.history(thread_id)
        runs = [r for r in [await self.store.find_run(i) for i in await self.store.thread_run_ids(thread_id)] if r]
        # Turno i del checkpoint <-> i-ésimo run que llegó a ejecutarse (los cancelados en
        # PENDING nunca escribieron en el checkpoint).
        ejecutados = [r for r in runs if r.started_at is not None]
        salida: list[dict[str, Any]] = []
        turno = -1
        for rol, texto in mensajes:
            if rol == "user":
                turno += 1
            run = ejecutados[turno] if 0 <= turno < len(ejecutados) else None
            salida.append(
                {
                    "role": rol,
                    "content": texto,
                    "run_id": run.run_id if run else None,
                    "created_at": (run.created_at if rol == "user" else run.finished_at) if run else None,
                }
            )
        return thread, salida

    async def thread_runs(self, thread_id: str) -> list[RunRecord]:
        await self.store.get_thread(thread_id)
        return [r for r in [await self.store.find_run(i) for i in await self.store.thread_run_ids(thread_id)] if r]

    # --- runs -----------------------------------------------------------------
    async def create_run(
        self,
        thread_id: str,
        message: str,
        *,
        licitacion_id: str | None = None,
        as_of_date: date | None = None,
        idempotency_key: str | None = None,
        request_id: str | None = None,
        fault: FaultKind | None = None,
    ) -> tuple[RunRecord, bool]:
        if licitacion_id and self.rt.registry is not None:
            ids = {d.doc_id for d in await self.rt.registry.list_documents() if d.doc_type == "pliego"}
            if ids and licitacion_id not in ids:
                raise NotFoundError(f"La licitación {licitacion_id} no está indexada (ver GET /documents).")
        run, creado = await self.store.create_run(
            thread_id,
            message,
            licitacion_id=licitacion_id,
            as_of_date=as_of_date,
            idempotency_key=idempotency_key,
            request_id=request_id,
            fault=fault,
        )
        if creado:
            logger.info("Run %s encolado en %s", run.run_id, thread_id)
        return run, creado

    async def get_run(self, run_id: str) -> RunRecord:
        return await self.store.get_run(run_id)

    async def approve(self, run_id: str, decision: ApprovalDecision) -> RunRecord:
        """Registra la decisión y reencola el run: un worker lo reanuda con Command(resume=...).

        Solo vale si el run espera aprobación (409 si no). La transición es atómica: dos
        aprobaciones simultáneas no pueden ganar las dos.
        """
        run = await self.store.get_run(run_id)
        if run.status is not RunStatus.AWAITING_APPROVAL:
            raise ConflictError(
                f"El run no está esperando aprobación (estado actual: {run.status.value}).",
                details={"status": run.status.value},
            )
        fase = (run.pending_action or {}).get("fase")
        decision = decision.model_copy(update={"fase": fase}) if fase else decision
        run = await self.store.transition(
            run_id,
            RunStatus.PENDING,
            expect={RunStatus.AWAITING_APPROVAL},
            resume_decision=decision,
            approvals=[*run.approvals, decision],
        )
        await self.store.enqueue(run_id)
        veredicto = "APROBADO" if decision.approved else "RECHAZADO"
        logger.info("Run %s: decisión %s de %s", run_id, veredicto, decision.approver)
        return run

    async def cancel(self, run_id: str) -> RunRecord:
        """PENDING / RUNNING / AWAITING_APPROVAL -> CANCELLED. Un worker que lo esté
        ejecutando lo detecta entre eventos y corta (el checkpoint queda consistente)."""
        run = await self.store.get_run(run_id)
        if run.status in TERMINAL_STATUSES:
            raise ConflictError(f"El run ya terminó ({run.status.value}): no se puede cancelar.")
        run = await self.store.transition(
            run_id,
            RunStatus.CANCELLED,
            expect={RunStatus.PENDING, RunStatus.RUNNING, RunStatus.AWAITING_APPROVAL},
            resume_decision=None,
        )
        await self.bus.publish(RunCompleted(run_id=run_id, status=RunStatus.CANCELLED, usage=run.usage))
        return run

    async def events(self, run_id: str, last_event_id: str | None) -> AsyncIterator[RunEvent | None]:
        """Eventos del run para el SSE (None = heartbeat). Valida el run y el Last-Event-ID
        ANTES de empezar a transmitir: después de la cabecera 200 ya no se puede responder 404."""
        await self.store.get_run(run_id)
        desde = validate_event_id(last_event_id)

        async def terminado() -> bool:
            estado = await self.store.get_status(run_id)
            return estado is None or estado in TERMINAL_STATUSES

        return self._eventos(run_id, desde, terminado)

    async def _eventos(self, run_id: str, desde: str, terminado: Any) -> AsyncIterator[RunEvent | None]:
        cerrado = False
        async for evento in self.bus.subscribe(
            run_id, desde, heartbeat_s=self.rt.settings.sse_heartbeat_s, is_finished=terminado
        ):
            cerrado = evento is not None and evento.type in ("run.completed", "run.failed")
            yield evento
        if not cerrado:
            # El run terminó sin evento de cierre en el stream (recortado o perdido): se
            # sintetiza desde el registro para que el cliente nunca quede esperando.
            run = await self.store.find_run(run_id)
            if run is not None and run.status is RunStatus.FAILED:
                yield RunFailed(run_id=run_id, error=run.error or ErrorInfo(type="unknown", message="El run falló."))
            elif run is not None:
                yield RunCompleted(run_id=run_id, status=run.status, final_answer=run.final_answer, usage=run.usage)

    # --- documentos -----------------------------------------------------------------
    async def list_documents(self) -> list[DocumentInfo]:
        if self.rt.registry is None:
            return []
        return await self.rt.registry.list_documents()

    async def get_document(self, doc_id: str) -> DocumentInfo:
        if self.rt.registry is None:
            raise NotFoundError(f"No existe el documento {doc_id}.")
        return await self.rt.registry.get_document(doc_id)

    def pliego_meta(self, doc_id: str) -> PliegoMetadata | None:
        """La fila de metadata.csv del pliego (None para la normativa o si no figura)."""
        return self.rt.pliegos.get(doc_id)

    async def get_page(self, doc_id: str, page: int) -> str:
        if self.rt.registry is None:
            raise NotFoundError(f"No existe el documento {doc_id}.")
        return await self.rt.registry.get_page(doc_id, page)

    async def pdf_path_for(self, info: DocumentInfo) -> Path | None:
        """Ruta del PDF original (data/raw/...), o None si no está: el visor usa el texto."""
        carpeta = self.rt.settings.pliegos_dir if info.doc_type == "pliego" else self.rt.settings.normativa_dir

        def buscar() -> Path | None:
            ruta = (carpeta / info.source_file).resolve()
            # Defensa: el nombre viene del registro, pero nunca se sirve algo fuera de data/raw.
            if carpeta.resolve() not in ruta.parents or ruta.suffix.lower() != ".pdf" or not ruta.is_file():
                return None
            return ruta

        return await asyncio.to_thread(buscar)  # stat en disco: fuera del event loop
