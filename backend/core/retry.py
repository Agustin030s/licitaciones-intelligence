"""Reintentos async con backoff exponencial y jitter (reutilizado de la pre-entrega 4, ahora async).

Solo se reintenta lo que puede mejorar esperando: rate limit (429), errores 5xx
y fallas de red. Una key inválida (401) o un request mal formado (400) fallarían igual.
"""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable

logger = logging.getLogger(__name__)


def is_retryable(exc: BaseException) -> bool:
    estado = getattr(exc, "status_code", None) or getattr(exc, "http_status", None) or getattr(exc, "status", None)
    if isinstance(estado, int):
        return estado == 429 or estado >= 500
    if isinstance(exc, ConnectionError | TimeoutError):
        return True
    nombre = type(exc).__name__
    return any(palabra in nombre for palabra in ("Connection", "Timeout", "RateLimit", "ServiceUnavailable"))


async def with_retries[T](
    operacion: Callable[[], Awaitable[T]],
    *,
    descripcion: str,
    intentos: int = 4,
    base_s: float = 1.0,
    max_s: float = 20.0,
) -> T:
    """Ejecuta `operacion` reintentando los errores transitorios (1 s, 2 s, 4 s... con jitter)."""
    for intento in range(1, intentos + 1):
        try:
            return await operacion()
        except Exception as exc:
            if intento == intentos or not is_retryable(exc):
                raise
            espera = min(max_s, base_s * 2 ** (intento - 1)) * random.uniform(0.8, 1.2)
            logger.warning(
                "%s falló (%s). Reintento %d/%d en %.1f s",
                descripcion,
                type(exc).__name__,
                intento,
                intentos - 1,
                espera,
            )
            await asyncio.sleep(espera)
    raise AssertionError("inalcanzable")  # pragma: no cover
