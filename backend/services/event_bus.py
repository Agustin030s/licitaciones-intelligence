"""Event bus de los runs sobre Redis Streams (ADR 0003).

- El worker publica cada RunEvent con XADD en `run:{id}:events` (MAXLEN aproximado + TTL).
- El SSE lee con XREAD BLOCK desde el último ID visto. El ID de cada entrada es el
  `id:` del evento SSE: con `Last-Event-ID` el cliente retoma exactamente donde se
  cortó, y uno que llega tarde ve todo desde el principio (Pub/Sub lo perdería).

XREAD BLOCK espera REDIS_BLOCK_TIMEOUT_S (2 s), MENOS que el socket_timeout de redis-py
(5 s por defecto). Si bloqueara más, redis-py cortaría con "Timeout reading from ...".
Por eso se lee en un bucle de esperas cortas, que de paso permite mandar heartbeats.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

from redis.asyncio import Redis

from backend.core.errors import AppError
from backend.domain.runs import CLOSING_EVENT_TYPES, RunEvent, parse_event

logger = logging.getLogger(__name__)

STREAM_START = "0-0"
_RE_STREAM_ID = re.compile(r"^\d+-\d+$")


class InvalidEventIdError(AppError):
    code = "invalid_last_event_id"
    status = 400
    title = "Last-Event-ID inválido"


def validate_event_id(valor: str | None) -> str:
    """El Last-Event-ID tiene que ser un ID de Redis Stream ("1734567890123-0")."""
    if not valor:
        return STREAM_START
    valor = valor.strip()
    if not _RE_STREAM_ID.match(valor):
        raise InvalidEventIdError(f"Last-Event-ID '{valor[:40]}' no es un ID de evento válido (formato <ms>-<n>).")
    return valor


class EventBus:
    def __init__(self, redis: Redis, *, maxlen: int, ttl_seconds: int, block_timeout_s: float = 2.0) -> None:
        self.redis: Any = redis  # decode_responses=True: str (los tipos de redis-py dicen bytes | str)
        self.maxlen = maxlen
        self.ttl = ttl_seconds
        self.block_ms = int(block_timeout_s * 1000)

    @staticmethod
    def key(run_id: str) -> str:
        return f"run:{run_id}:events"

    async def publish(self, event: RunEvent) -> str:
        """XADD del evento (sin su `id`, que lo asigna Redis). Devuelve el ID de la entrada."""
        clave = self.key(event.run_id)
        async with self.redis.pipeline(transaction=True) as pipe:
            # approximate=True ("MAXLEN ~"): Redis recorta por nodos enteros, mucho más barato.
            pipe.xadd(clave, {"data": event.model_dump_json(exclude={"id"})}, maxlen=self.maxlen, approximate=True)
            pipe.expire(clave, self.ttl)
            entry_id, _ = await pipe.execute()
        return str(entry_id)

    async def read(self, run_id: str, after: str = STREAM_START, count: int = 500) -> list[RunEvent]:
        """Lectura NO bloqueante (XRANGE exclusivo): para tests, el smoke test y GET de depuración."""
        inicio = after if after == STREAM_START else f"({after}"
        filas = await self.redis.xrange(self.key(run_id), min=inicio, max="+", count=count)
        return [self._parse(entry_id, campos) for entry_id, campos in filas]

    async def subscribe(
        self,
        run_id: str,
        last_id: str = STREAM_START,
        *,
        heartbeat_s: float = 15.0,
        is_finished: Callable[[], Awaitable[bool]] | None = None,
    ) -> AsyncIterator[RunEvent | None]:
        """Eventos del run desde `last_id` (exclusivo). `None` = heartbeat (no hubo eventos en
        `heartbeat_s`). Termina después de run.completed / run.failed.

        `is_finished`: red de seguridad para no dejar un cliente esperando para siempre si el
        run terminó pero su stream no tiene el evento de cierre (p. ej. lo recortó MAXLEN o
        se cayó Redis justo al publicar). Si el run terminó y no quedan eventos, se corta.
        """
        clave = self.key(run_id)
        ultimo_envio = time.monotonic()
        while True:
            respuesta = await self.redis.xread({clave: last_id}, count=100, block=self.block_ms)
            entradas = respuesta[0][1] if respuesta else []
            for entry_id, campos in entradas:
                last_id = entry_id
                evento = self._parse(entry_id, campos)
                yield evento
                ultimo_envio = time.monotonic()
                if evento.type in CLOSING_EVENT_TYPES:
                    return
            if entradas:
                continue
            if is_finished is not None and await is_finished():
                # Última lectura: un evento de cierre pudo llegar entre el XREAD y la consulta.
                for evento in await self.read(run_id, last_id):
                    yield evento
                    if evento.type in CLOSING_EVENT_TYPES:
                        return
                return
            if time.monotonic() - ultimo_envio >= heartbeat_s:
                yield None
                ultimo_envio = time.monotonic()

    @staticmethod
    def _parse(entry_id: str, campos: dict[str, str]) -> RunEvent:
        evento = parse_event(campos["data"])
        evento.id = entry_id
        return evento
