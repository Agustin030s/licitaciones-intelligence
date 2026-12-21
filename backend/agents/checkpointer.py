"""Fábrica del checkpointer (ADR 0002): Redis en producción, SQLite o memoria en desarrollo.

Se abre UNA vez (en el lifespan de la API o del worker) y lo comparten todos los
runs: el estado de cada thread queda bajo su thread_id.

Por qué los serializadores se configuran a mano (lista de tipos permitidos):
- Redis guarda el estado como JSON y, por seguridad, SOLO reconstruye las clases
  de la lista. Sin ella, un Finding o un RequisitosLicitacion volverían como dict
  al reanudar un run (después de un interrupt) y el código fallaría con
  AttributeError. Fue el error que encontramos en el M7.
- Memoria y SQLite usan msgpack: hoy aceptan cualquier tipo con una advertencia,
  y LangGraph anuncia que en una versión futura los tipos no registrados se
  bloquearán. Registrarlos ya deja el comportamiento estricto y sin sorpresas.
La lista sale de STATE_MODELS y de lo alcanzable desde ahí (test_checkpointer la verifica).
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from enum import Enum
from typing import Any, get_args, get_origin

from pydantic import BaseModel

from backend.core.config import Settings

from .state import STATE_MODELS

logger = logging.getLogger(__name__)


def tipos_alcanzables(raices: Iterable[type[BaseModel]]) -> set[type]:
    """Modelos Pydantic y enums alcanzables desde las raíces (recorriendo los campos)."""
    vistos: set[type] = set()
    pendientes: list[Any] = list(raices)
    while pendientes:
        tipo = pendientes.pop()
        if isinstance(tipo, type) and issubclass(tipo, BaseModel | Enum):
            if tipo in vistos:
                continue
            vistos.add(tipo)
            if issubclass(tipo, BaseModel):
                pendientes += [f.annotation for f in tipo.model_fields.values()]
        elif get_origin(tipo) is not None or get_args(tipo):
            pendientes += list(get_args(tipo))
    return vistos


def allowed_json_modules() -> list[tuple[str, ...]]:
    """Formato del serializador JSON (Redis): (módulo, separado, por, puntos, Clase)."""
    return sorted((*t.__module__.split("."), t.__name__) for t in tipos_alcanzables(STATE_MODELS))


def allowed_msgpack_modules() -> list[tuple[str, str]]:
    """Formato del serializador msgpack (memoria y SQLite): (módulo, Clase)."""
    return sorted((t.__module__, t.__name__) for t in tipos_alcanzables(STATE_MODELS))


def redis_serializer() -> Any:
    from langgraph.checkpoint.redis.jsonplus_redis import JsonPlusRedisSerializer

    return JsonPlusRedisSerializer(allowed_json_modules=allowed_json_modules())


def msgpack_serializer() -> Any:
    from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

    return JsonPlusSerializer(allowed_msgpack_modules=allowed_msgpack_modules())


@asynccontextmanager
async def open_checkpointer(settings: Settings) -> AsyncIterator[Any]:
    """Abre el checkpointer configurado (CHECKPOINTER=redis|sqlite|memory) y lo cierra al salir."""
    if settings.checkpointer == "memory":
        from langgraph.checkpoint.memory import InMemorySaver

        yield InMemorySaver(serde=msgpack_serializer())
        return

    if settings.checkpointer == "sqlite":
        import aiosqlite
        from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

        settings.sqlite_checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
        # Igual que AsyncSqliteSaver.from_conn_string, pero con el serializador estricto.
        async with aiosqlite.connect(str(settings.sqlite_checkpoint_path)) as conn:
            yield AsyncSqliteSaver(conn, serde=msgpack_serializer())
        return

    from langgraph.checkpoint.redis.aio import AsyncRedisSaver

    # Requiere Redis con los módulos JSON y Search (redis:8 los trae; /health lo verifica).
    # TTL en MINUTOS, igual que la vida del run; refresh_on_read renueva el plazo al reanudar.
    saver = AsyncRedisSaver(
        redis_url=settings.redis_url,
        ttl={"default_ttl": max(1, settings.run_ttl_seconds // 60), "refresh_on_read": True},
    )
    saver.serde = redis_serializer()
    try:
        await saver.asetup()  # crea los índices (idempotente)
        yield saver
    finally:
        await saver.__aexit__(None, None, None)
