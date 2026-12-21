"""API REST (FastAPI) del Analista de Licitaciones.

    uvicorn backend.app.main:app --reload      # desarrollo (necesita Redis)
    docker compose up -d                       # todo junto (Fase 5)

Por qué TODO es async: FastAPI corre los `async def` en un único event loop, que
comparten también los workers in-process. Una llamada síncrona adentro (redis.Redis,
requests, time.sleep, leer un archivo) congela el loop y frena a TODOS. Por eso solo
hay clientes async (redis.asyncio, httpx.AsyncClient) y lo bloqueante (Chroma, disco)
va con asyncio.to_thread.

La API no conoce LangGraph: los routers llaman a services/ (RunService) y el lifespan
solo arranca y detiene el runtime y el pool de workers.
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from backend import __version__
from backend.app.errors import install_error_handlers
from backend.app.routers import documents, health, runs, threads
from backend.core.config import Settings, get_settings
from backend.core.logging_setup import configure_logging, request_id_var
from backend.core.observability import init_observability
from backend.services.run_executor import WorkerPool, recover_runs
from backend.services.run_service import RunService
from backend.services.runtime import Runtime, open_runtime

logger = logging.getLogger(__name__)

RuntimeFactory = Callable[[Settings], AbstractAsyncContextManager[Runtime]]
_RE_REQUEST_ID = re.compile(r"^[A-Za-z0-9._\-]{1,64}$")


class RequestIdMiddleware:
    """Un id de correlación por request: el del header X-Request-ID si es válido, o uno nuevo.

    Se guarda en request.state, en una ContextVar (TODOS los logs del request lo llevan) y
    vuelve en la respuesta. Al crear un run, viaja al RunRecord y de ahí a la traza.
    ASGI puro (no BaseHTTPMiddleware): no interfiere con el streaming del SSE.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        entrante = dict(scope.get("headers") or []).get(b"x-request-id", b"").decode("latin-1")
        rid = entrante if _RE_REQUEST_ID.match(entrante) else uuid.uuid4().hex[:16]
        scope.setdefault("state", {})["request_id"] = rid
        token = request_id_var.set(rid)

        async def enviar(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers") or [])
                if not any(k.lower() == b"x-request-id" for k, _ in headers):
                    headers.append((b"x-request-id", rid.encode()))
                message["headers"] = headers
            await send(message)

        try:
            await self.app(scope, receive, enviar)
        finally:
            request_id_var.reset(token)


def create_app(settings: Settings | None = None, *, runtime_factory: RuntimeFactory | None = None) -> FastAPI:
    """Fábrica de la app. Los tests pasan su propia configuración y un runtime con fakes."""
    settings = settings or get_settings()
    fabrica: RuntimeFactory = runtime_factory or open_runtime

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        configure_logging(settings.log_level, json_output=settings.log_json)
        observabilidad = await init_observability(settings)
        try:
            async with fabrica(settings) as rt:
                rt.observability = observabilidad
                app.state.runtime = rt
                app.state.service = RunService(rt)
                pool: WorkerPool | None = None
                if settings.worker_concurrency > 0:
                    await recover_runs(rt)
                    pool = WorkerPool(rt, settings.worker_concurrency, prefix="api-worker")
                    pool.start()
                app.state.worker_pool = pool
                logger.info(
                    "API lista (%s workers in-process, checkpointer=%s)",
                    settings.worker_concurrency,
                    settings.checkpointer,
                )
                try:
                    yield
                finally:
                    if pool is not None:
                        await pool.stop(settings.shutdown_grace_s)
        finally:
            observabilidad.shutdown()

    app = FastAPI(
        title="Analista de Licitaciones Públicas — API",
        version=__version__,
        description=(
            "RAG + agentes (supervisor y especialistas) sobre pliegos de COMPR.AR y la normativa de "
            "compras públicas. Los runs corren en workers: `POST /threads/{id}/runs` responde 202 y "
            "el resultado llega por SSE (`GET /runs/{id}/stream`)."
        ),
        lifespan=lifespan,
        openapi_tags=[
            {"name": "threads", "description": "Conversaciones (el historial vive en el checkpointer)."},
            {"name": "runs", "description": "Ejecuciones: encolar, seguir por SSE, aprobar (HITL), cancelar."},
            {"name": "documents", "description": "Pliegos y normativa indexados; visor de citas."},
            {"name": "health", "description": "Salud y readiness."},
        ],
    )
    app.state.settings = settings
    install_error_handlers(app)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Content-Type", "Idempotency-Key", "X-Approval-Key", "X-Request-ID", "Last-Event-ID"],
        expose_headers=["X-Request-ID", "Location", "Retry-After"],
    )
    # Último en agregarse = primero en ejecutarse: el request_id existe para todo lo demás.
    app.add_middleware(RequestIdMiddleware)
    for router in (threads.router, runs.router, documents.router, health.router):
        app.include_router(router, prefix=settings.api_prefix)
    return app


def __getattr__(nombre: str) -> Any:
    # `uvicorn backend.app.main:app`: la app se crea recién cuando uvicorn la pide (no al
    # importar el módulo en los tests, que construyen la suya con create_app()).
    if nombre == "app":
        return create_app()
    raise AttributeError(nombre)
