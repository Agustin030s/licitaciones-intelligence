"""Runtime completo para tests de servicios, worker y API: fakeredis + LLMs simulados + corpus."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any

import fakeredis

from backend.core.config import Settings
from backend.core.llm import LLMBundle
from backend.services.runtime import Runtime, open_runtime
from backend.tests.agent_fakes import HOY, FakeBuscador, FakePaginas, cargar_corpus, llms_escenario, perfil

APPROVAL_KEY = "clave-de-aprobacion-test"


def fake_runtime_factory(
    llms: LLMBundle | None = None, redis: Any = None, **kwargs: Any
) -> Callable[[Settings], AbstractAsyncContextManager[Runtime]]:
    """Fábrica para create_app(runtime_factory=...) y para los tests del worker."""
    redis = redis if redis is not None else fakeredis.FakeAsyncRedis(decode_responses=True)
    buscador = kwargs.pop("buscador", None)

    @asynccontextmanager
    async def fabrica(settings: Settings) -> AsyncIterator[Runtime]:
        corpus = cargar_corpus()
        async with open_runtime(
            settings,
            redis=redis,
            llms=llms or llms_escenario(),
            buscador=buscador or FakeBuscador(corpus),
            registry=FakePaginas(corpus),
            perfil=perfil(),
            pliegos={},
            hoy=lambda: HOY,
            **kwargs,
        ) as rt:
            yield rt

    return fabrica


def service_settings(make_settings: Callable[..., Settings], **overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "redis_block_timeout_s": 0.05,  # BRPOP/XREAD cortos: los tests no esperan 2 s por vuelta
        "sse_heartbeat_s": 0.2,
        "worker_concurrency": 0,
        "hitl_cost_threshold_usd": 10,  # sin aprobación de presupuesto salvo que el test la pida
        "approval_api_key": APPROVAL_KEY,
        "rate_limit_runs_per_minute": 50,
    }
    return make_settings(**(base | overrides))
