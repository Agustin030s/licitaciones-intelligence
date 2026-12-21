"""Cliente de Redis (SIEMPRE redis.asyncio) y verificación de los módulos JSON + Search.

Por qué el cliente async: la API y los workers in-process comparten un único event
loop. Una llamada síncrona a Redis lo congelaría y frenaría TODAS las peticiones.

Timeouts: redis-py corta cualquier lectura que tarde más que `socket_timeout` (5 s
por defecto) con "Timeout reading from ...". Por eso las lecturas bloqueantes
(BRPOP de la cola, XREAD BLOCK del event bus) esperan REDIS_BLOCK_TIMEOUT_S (2 s),
menos que el socket_timeout, y se repiten en un bucle. Config lo valida al arrancar.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from typing import Any

from redis.asyncio import Redis
from redis.exceptions import ResponseError

from backend.core.config import Settings

logger = logging.getLogger(__name__)

# Nombres con que MODULE LIST reporta cada módulo según la versión/imagen de Redis.
_ALIAS_MODULOS: dict[str, frozenset[str]] = {
    "RedisJSON": frozenset({"rejson", "redisjson", "json"}),
    "RediSearch": frozenset({"search", "ft", "redisearch", "searchlight"}),
}
MENSAJE_FALTAN_MODULOS = (
    "Faltan módulos de Redis: {faltan}. El checkpointer (AsyncRedisSaver) necesita RedisJSON y "
    "RediSearch: usá la imagen redis:8 (los trae incluidos) o redis/redis-stack-server, "
    "o CHECKPOINTER=sqlite para desarrollar sin ellos."
)


def create_redis(settings: Settings) -> Redis:
    """Cliente async con decode_responses (str, no bytes) y los timeouts de la configuración."""
    return Redis.from_url(
        settings.redis_url,
        decode_responses=True,
        socket_timeout=settings.redis_socket_timeout_s,
        socket_connect_timeout=settings.redis_socket_timeout_s,
        health_check_interval=30,
    )


@dataclass
class ModulesCheck:
    ok: bool
    detail: str
    missing: list[str] = field(default_factory=list)


def _nombres(modulos: Any) -> set[str]:
    nombres: set[str] = set()
    for m in modulos or []:
        nombre = m.get("name") if isinstance(m, dict) else None
        if nombre:
            nombres.add(str(nombre).lower())
    return nombres


async def check_redis_modules(redis: Any) -> ModulesCheck:
    """¿Están RedisJSON y RediSearch? Primero MODULE LIST; si está restringido (Redis
    gestionados) o no es concluyente, una prueba funcional: JSON.SET/JSON.GET y FT._LIST."""
    try:
        nombres = _nombres(await redis.module_list())
        faltan = [m for m, alias in _ALIAS_MODULOS.items() if not nombres & alias]
        if not faltan:
            return ModulesCheck(True, f"MODULE LIST: {', '.join(sorted(nombres))}")
    except ResponseError as exc:
        logger.debug("MODULE LIST no disponible (%s): se prueba con comandos", exc)

    faltan = []
    clave = f"health:json:{uuid.uuid4().hex}"
    try:
        await redis.execute_command("JSON.SET", clave, "$", '{"ok":1}')
        await redis.execute_command("JSON.GET", clave)
    except ResponseError:
        faltan.append("RedisJSON")
    finally:
        await redis.delete(clave)
    try:
        await redis.execute_command("FT._LIST")
    except ResponseError:
        faltan.append("RediSearch")
    if faltan:
        return ModulesCheck(False, MENSAJE_FALTAN_MODULOS.format(faltan=", ".join(faltan)), faltan)
    return ModulesCheck(True, "prueba funcional: JSON.SET y FT._LIST responden")
