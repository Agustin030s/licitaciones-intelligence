"""GET /health (estado de cada componente) y GET /ready (¿puede recibir tráfico?)."""

from __future__ import annotations

from fastapi import APIRouter, Request, Response, status

from backend import __version__
from backend.app.deps import RuntimeDep
from backend.app.schemas.health import ComponentHealth, HealthOut, ReadyOut
from backend.services.health import check_all, missing_for_ready, overall

router = APIRouter(tags=["health"])


def _workers_vivos(request: Request) -> int | None:
    pool = getattr(request.app.state, "worker_pool", None)
    return pool.alive if pool is not None else None


@router.get("/health", summary="Salud de cada componente")
async def health(request: Request, runtime: RuntimeDep) -> HealthOut:
    """redis, redis_modules (JSON + Search), checkpointer, vector_store, llm, phoenix y workers.
    Siempre 200: el estado está en el cuerpo (`ok`, `degraded` o `down`)."""
    componentes = await check_all(runtime, workers_alive=_workers_vivos(request))
    return HealthOut(
        status=overall(componentes),
        version=__version__,
        components={
            k: ComponentHealth(status=c.status, detail=c.detail, latency_ms=c.latency_ms)
            for k, c in componentes.items()
        },
    )


@router.get(
    "/ready",
    summary="Readiness (para el orquestador de contenedores)",
    responses={503: {"model": ReadyOut, "description": "Falta un componente crítico."}},
)
async def ready(request: Request, response: Response, runtime: RuntimeDep) -> ReadyOut:
    """200 si Redis, sus módulos y el checkpointer responden; 503 si falta alguno."""
    faltan = missing_for_ready(await check_all(runtime, workers_alive=_workers_vivos(request)))
    if faltan:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return ReadyOut(ready=not faltan, missing=faltan)
