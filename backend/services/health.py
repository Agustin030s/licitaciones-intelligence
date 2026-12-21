"""Chequeos de salud de cada componente (los usan GET /health y GET /ready).

Todos son async y con timeout corto: el load test mide /health DURANTE la carga
para demostrar que el event loop no se bloquea. Un chequeo lento o colgado no
puede arrastrar al endpoint: cada uno corre con su propio límite de tiempo.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal

from backend.core.observability import phoenix_reachable
from backend.services.redis_client import check_redis_modules
from backend.services.runtime import Runtime

Status = Literal["up", "down", "degraded", "disabled"]
TIMEOUT_CHEQUEO_S = 2.0
# Sin estos componentes la API no sirve: /ready responde 503.
CRITICOS = ("redis", "redis_modules", "checkpointer")


@dataclass
class Component:
    status: Status
    detail: str | None = None
    latency_ms: float | None = None


async def _medir(chequeo: Callable[[], Awaitable[Component]]) -> Component:
    t0 = time.perf_counter()
    try:
        async with asyncio.timeout(TIMEOUT_CHEQUEO_S):
            resultado = await chequeo()
    except TimeoutError:
        resultado = Component("down", f"sin respuesta en {TIMEOUT_CHEQUEO_S:.0f} s")
    except Exception as exc:
        resultado = Component("down", f"{type(exc).__name__}: {str(exc)[:200]}")
    resultado.latency_ms = round((time.perf_counter() - t0) * 1000, 1)
    return resultado


async def check_all(rt: Runtime, *, workers_alive: int | None) -> dict[str, Component]:
    s = rt.settings

    async def redis() -> Component:
        await rt.redis.ping()
        return Component("up", f"cola: {await rt.store.queue_length()} run(s) esperando")

    async def modulos() -> Component:
        resultado = await check_redis_modules(rt.redis)
        if resultado.ok:
            return Component("up", resultado.detail)
        # Solo son imprescindibles si el checkpointer es Redis.
        return Component("down" if s.checkpointer == "redis" else "degraded", resultado.detail)

    async def checkpointer() -> Component:
        if s.checkpointer == "memory":
            return Component("degraded", "CHECKPOINTER=memory: las conversaciones se pierden al reiniciar")
        nombre = type(rt.checkpointer).__name__
        if s.checkpointer == "sqlite":
            return Component("up", f"{nombre} en {s.sqlite_checkpoint_path.name}")
        return Component("up", nombre)

    async def vector_store() -> Component:
        if rt.vector_store is None:
            return Component("disabled", "sin vector store configurado")
        if rt.search_guard is not None:
            try:
                await rt.search_guard.abrir()
            except Exception as exc:  # colección inexistente o incompatible: el detalle dice qué hacer
                return Component("down", f"{type(exc).__name__}: {exc}")
        ok, detalle = await rt.vector_store.healthcheck()
        return Component("up" if ok else "down", detalle)

    async def phoenix() -> Component:
        if s.observability_backend != "phoenix":
            return Component("disabled", f"OBSERVABILITY_BACKEND={s.observability_backend}")
        ok, detalle = await phoenix_reachable(s)
        # Phoenix caído NO tumba nada: las trazas se pierden, el servicio sigue.
        return Component("up" if ok else "degraded", detalle)

    async def llm() -> Component:
        if rt.llm_error is not None:
            return Component("down", rt.llm_error.message)
        return Component("up", f"{s.llm_provider}: {s.supervisor_model} / {s.specialist_model}")

    async def workers() -> Component:
        if workers_alive is None or s.worker_concurrency == 0:
            return Component("disabled", "WORKER_CONCURRENCY=0: los runs los ejecuta el servicio `worker`")
        if workers_alive < s.worker_concurrency:
            return Component("degraded", f"{workers_alive}/{s.worker_concurrency} workers in-process vivos")
        return Component("up", f"{workers_alive} workers in-process")

    chequeos = {
        "redis": redis,
        "redis_modules": modulos,
        "checkpointer": checkpointer,
        "vector_store": vector_store,
        "llm": llm,
        "phoenix": phoenix,
        "workers": workers,
    }
    resultados = await asyncio.gather(*(_medir(c) for c in chequeos.values()))
    return dict(zip(chequeos, resultados, strict=True))


def overall(componentes: dict[str, Component]) -> Literal["ok", "degraded", "down"]:
    if any(componentes[c].status == "down" for c in CRITICOS if c in componentes):
        return "down"
    if any(c.status in ("down", "degraded") for c in componentes.values()):
        return "degraded"
    return "ok"


def missing_for_ready(componentes: dict[str, Component]) -> list[str]:
    return [c for c in CRITICOS if c in componentes and componentes[c].status == "down"]
