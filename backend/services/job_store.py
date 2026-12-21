"""Runs, threads y la cola de trabajo, en Redis (SIEMPRE redis.asyncio).

Claves:
- run:{id}                 hash con el RunRecord (un campo JSON por atributo), con TTL.
- runs:status:{ESTADO}     set con los IDs en cada estado (recuperación al arrancar, métricas).
- runs:queue               lista: la API hace LPUSH y los workers BRPOP (FIFO).
- thread:{id}              hash con el ThreadRecord, con TTL.
- thread:{id}:runs         lista de run_ids del thread, en orden.
- threads:index            sorted set thread_id -> updated_at (GET /threads, más reciente primero).
- idem:{thread}:{key}      run_id creado con esa Idempotency-Key (el reintento del cliente no duplica).
- lease:run:{id}           el worker que procesa el run (SET NX EX: uno solo a la vez).

Toda escritura que toca más de una clave va en MULTI/EXEC, y las que dependen de
lo leído usan WATCH (transacción optimista): si otro proceso modifica la clave entre
la lectura y la escritura, EXEC falla y se reintenta con el valor nuevo. Así dos
POST /approval simultáneos nunca aprueban dos veces: uno gana y el otro recibe 409.
"""

from __future__ import annotations

import json
import logging
import re
import time
import uuid
from collections.abc import Callable
from datetime import date
from typing import Any

from pydantic import BaseModel
from redis.asyncio import Redis
from redis.exceptions import WatchError

from backend.core.errors import ConflictError, InvalidTransitionError, NotFoundError, StorageError
from backend.core.observability import traced
from backend.domain.runs import (
    TERMINAL_STATUSES,
    FaultKind,
    RunRecord,
    RunStatus,
    ThreadRecord,
    can_transition,
    utcnow,
)

logger = logging.getLogger(__name__)

QUEUE_KEY = "runs:queue"
THREADS_INDEX = "threads:index"
MAX_REINTENTOS_WATCH = 10


def new_id(prefijo: str) -> str:
    """IDs opacos con prefijo legible (run_..., thr_...): se distinguen a simple vista en los logs."""
    return f"{prefijo}_{uuid.uuid4().hex}"


def _titulo(mensaje: str, largo: int = 60) -> str:
    return mensaje if len(mensaje) <= largo else mensaje[: largo - 1].rstrip() + "…"


def _a_hash(campos: dict[str, Any]) -> dict[str, str]:
    """Cada atributo como JSON: el hash se lee campo a campo (HGET run:x status) y se
    reescribe solo lo que cambia."""
    return {k: json.dumps(v, ensure_ascii=False, default=str) for k, v in campos.items()}


_CITA_PLIEGO = re.compile(r"\[(pliego-[a-z0-9_\-]+) p\.\d+\]")


def pliegos_del_resultado(resultado: dict[str, Any] | None) -> set[str]:
    """El pliego analizado y los pliegos citados en la respuesta de un run terminado."""
    if not resultado:
        return set()
    pliegos = {m for fuente in resultado.get("sources") or [] for m in _CITA_PLIEGO.findall(fuente)}
    if resultado.get("licitacion_id"):
        pliegos.add(resultado["licitacion_id"])
    return pliegos


def _de_hash[M: BaseModel](modelo: type[M], datos: dict[str, str]) -> M:
    return modelo.model_validate({k: json.loads(v) for k, v in datos.items()})


class JobStore:
    """Persistencia de runs y threads + cola de trabajo. No conoce LangGraph ni FastAPI."""

    def __init__(self, redis: Redis, *, ttl_seconds: int, block_timeout_s: float = 2.0) -> None:
        # El cliente tiene decode_responses=True (ver services/redis_client.py): devuelve str.
        # Los tipos de redis-py no lo reflejan (bytes | str), por eso se guarda como Any.
        self.redis: Any = redis
        self.ttl = ttl_seconds
        self.block_timeout_s = block_timeout_s

    # --- claves ---------------------------------------------------------------
    @staticmethod
    def run_key(run_id: str) -> str:
        return f"run:{run_id}"

    @staticmethod
    def thread_key(thread_id: str) -> str:
        return f"thread:{thread_id}"

    @staticmethod
    def status_key(status: RunStatus) -> str:
        return f"runs:status:{status.value}"

    # ======================================================================
    # Threads
    # ======================================================================
    @traced("job_store.create_thread", only_with_parent=True)
    async def create_thread(self, title: str | None = None) -> ThreadRecord:
        thread = ThreadRecord(thread_id=new_id("thr"), title=title)
        async with self.redis.pipeline(transaction=True) as pipe:
            pipe.hset(
                self.thread_key(thread.thread_id),
                mapping=_a_hash(thread.model_dump(mode="json", exclude={"licitacion_ids"})),
            )
            pipe.expire(self.thread_key(thread.thread_id), self.ttl)
            pipe.zadd(THREADS_INDEX, {thread.thread_id: thread.updated_at.timestamp()})
            await pipe.execute()
        return thread

    def licitaciones_key(self, thread_id: str) -> str:
        return f"{self.thread_key(thread_id)}:licitaciones"

    @staticmethod
    def _thread(datos: dict[str, str], licitaciones: set[str] | list[str]) -> ThreadRecord:
        datos = {k: v for k, v in datos.items() if k != "licitacion_ids"}
        return _de_hash(ThreadRecord, datos).model_copy(update={"licitacion_ids": sorted(licitaciones)})

    async def get_thread(self, thread_id: str) -> ThreadRecord:
        async with self.redis.pipeline(transaction=False) as pipe:
            pipe.hgetall(self.thread_key(thread_id))
            pipe.smembers(self.licitaciones_key(thread_id))
            datos, licitaciones = await pipe.execute()
        if not datos:
            raise NotFoundError(f"No existe la conversación {thread_id}.")
        return self._thread(datos, licitaciones)

    async def list_threads(self, *, limit: int = 50, offset: int = 0) -> tuple[list[ThreadRecord], int]:
        ids = await self.redis.zrevrange(THREADS_INDEX, offset, offset + limit - 1)
        async with self.redis.pipeline(transaction=False) as pipe:
            for thread_id in ids:
                pipe.hgetall(self.thread_key(thread_id))
                pipe.smembers(self.licitaciones_key(thread_id))
            resultados = await pipe.execute()
        filas, licitaciones = resultados[::2], resultados[1::2]
        vencidos = [t for t, datos in zip(ids, filas, strict=True) if not datos]
        if vencidos:  # el hash expiró por TTL: se limpia el índice
            await self.redis.zrem(THREADS_INDEX, *vencidos)
        threads = [self._thread(datos, lic) for datos, lic in zip(filas, licitaciones, strict=True) if datos]
        return threads, int(await self.redis.zcard(THREADS_INDEX))

    async def thread_run_ids(self, thread_id: str) -> list[str]:
        return list(await self.redis.lrange(f"{self.thread_key(thread_id)}:runs", 0, -1))

    # ======================================================================
    # Runs
    # ======================================================================
    @traced("job_store.create_run", only_with_parent=True)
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
        """Crea el run en PENDING y lo encola. Devuelve (run, creado).

        - Idempotency-Key: `SET idem:... NX` es atómico. Si la key ya existía se devuelve
          el run original (creado=False) y NO se encola otro.
        - Un solo run activo por thread: si hay uno en curso, 409. Dos runs a la vez
          sobre el mismo thread escribirían el mismo checkpoint y se pisarían.
        """
        run_id = new_id("run")
        idem = f"idem:{thread_id}:{idempotency_key}" if idempotency_key else None
        if idem and not await self.redis.set(idem, run_id, nx=True, ex=self.ttl):
            # La key ya existía: es un reintento del cliente.
            previo = await self.redis.get(idem)
            existente = await self.find_run(previo) if previo else None
            if existente is not None:
                return existente, False
            await self.redis.set(idem, run_id, ex=self.ttl)  # apuntaba a un run vencido: se reutiliza
        try:
            run = await self._crear_run_atomico(
                RunRecord(
                    run_id=run_id,
                    thread_id=thread_id,
                    message=message,
                    licitacion_id=licitacion_id,
                    as_of_date=as_of_date,
                    idempotency_key=idempotency_key,
                    request_id=request_id,
                    fault=fault,
                )
            )
        except Exception:
            if idem:  # el run no se creó: la key no debe quedar apuntando a la nada
                await self.redis.delete(idem)
            raise
        return run, True

    async def _crear_run_atomico(self, run: RunRecord) -> RunRecord:
        clave_thread = self.thread_key(run.thread_id)
        for _ in range(MAX_REINTENTOS_WATCH):
            async with self.redis.pipeline(transaction=True) as pipe:
                try:
                    await pipe.watch(clave_thread)
                    datos = await pipe.hgetall(clave_thread)
                    if not datos:
                        raise NotFoundError(f"No existe la conversación {run.thread_id}.")
                    thread = _de_hash(ThreadRecord, datos)
                    if thread.active_run_id:
                        activo = await self.find_run(thread.active_run_id)
                        if activo is not None and activo.status not in TERMINAL_STATUSES:
                            raise ConflictError(
                                f"La conversación ya tiene un run en curso ({activo.run_id}, {activo.status.value}). "
                                "Esperá a que termine, respondé la aprobación pendiente o cancelalo.",
                                details={"active_run_id": activo.run_id, "status": activo.status.value},
                            )
                    ahora = utcnow()
                    pipe.multi()
                    pipe.hset(self.run_key(run.run_id), mapping=_a_hash(run.model_dump(mode="json")))
                    pipe.expire(self.run_key(run.run_id), self.ttl)
                    pipe.sadd(self.status_key(RunStatus.PENDING), run.run_id)
                    pipe.rpush(f"{clave_thread}:runs", run.run_id)
                    pipe.expire(f"{clave_thread}:runs", self.ttl)
                    pipe.hset(
                        clave_thread,
                        mapping=_a_hash(
                            {
                                "active_run_id": run.run_id,
                                "run_count": thread.run_count + 1,
                                "last_status": RunStatus.PENDING.value,
                                "updated_at": ahora,
                                # Sin título, el primer mensaje lo nombra (la lista del frontend lo muestra).
                                "title": thread.title or _titulo(run.message),
                                "first_message": thread.first_message or _titulo(run.message),
                            }
                        ),
                    )
                    pipe.expire(clave_thread, self.ttl)
                    if run.licitacion_id:
                        pipe.sadd(self.licitaciones_key(run.thread_id), run.licitacion_id)
                        pipe.expire(self.licitaciones_key(run.thread_id), self.ttl)
                    pipe.zadd(THREADS_INDEX, {run.thread_id: ahora.timestamp()})
                    # Encolar DENTRO de la transacción: nunca queda un run creado pero sin encolar.
                    pipe.lpush(QUEUE_KEY, run.run_id)
                    await pipe.execute()
                    return run
                except WatchError:
                    logger.debug("Conflicto concurrente al crear un run en %s: se reintenta", run.thread_id)
        raise StorageError("No se pudo crear el run (demasiados conflictos concurrentes).")

    async def find_run(self, run_id: str) -> RunRecord | None:
        datos = await self.redis.hgetall(self.run_key(run_id))
        return _de_hash(RunRecord, datos) if datos else None

    async def get_run(self, run_id: str) -> RunRecord:
        run = await self.find_run(run_id)
        if run is None:
            raise NotFoundError(f"No existe el run {run_id} (o venció su TTL).")
        return run

    async def ids_in_status(self, status: RunStatus) -> list[str]:
        return list(await self.redis.smembers(self.status_key(status)))

    async def get_status(self, run_id: str) -> RunStatus | None:
        """Solo el estado (HGET): el worker lo consulta seguido para detectar una cancelación."""
        crudo = await self.redis.hget(self.run_key(run_id), "status")
        return RunStatus(json.loads(crudo)) if crudo else None

    @traced("job_store.transition", only_with_parent=True)
    async def transition(
        self, run_id: str, new: RunStatus, *, expect: set[RunStatus] | None = None, **fields: Any
    ) -> RunRecord:
        """Cambia el estado validando la transición contra la máquina de estados del dominio.

        `expect` exige además un estado de origen concreto (p. ej. aprobar solo desde
        AWAITING_APPROVAL). Si no se cumple: InvalidTransitionError (409 en la API).
        """

        def cambios(actual: RunRecord) -> dict[str, Any]:
            if not can_transition(actual.status, new) or (expect is not None and actual.status not in expect):
                raise InvalidTransitionError(
                    f"El run {run_id} está en {actual.status.value}: no puede pasar a {new.value}.",
                    details={"status": actual.status.value, "requested": new.value},
                )
            ahora = utcnow()
            resultado: dict[str, Any] = {"status": new, **fields}
            if new is RunStatus.RUNNING and actual.started_at is None:
                resultado.setdefault("started_at", ahora)
            if new in TERMINAL_STATUSES:
                resultado.setdefault("finished_at", ahora)
            return resultado

        return await self._modificar(run_id, cambios)

    @traced("job_store.update", only_with_parent=True)
    async def update(self, run_id: str, **fields: Any) -> RunRecord:
        """Actualiza campos SIN cambiar el estado (uso de tokens, trace_id, costo estimado)."""
        return await self._modificar(run_id, lambda _actual: dict(fields))

    async def _modificar(self, run_id: str, calcular: Callable[[RunRecord], dict[str, Any]]) -> RunRecord:
        clave = self.run_key(run_id)
        for _ in range(MAX_REINTENTOS_WATCH):
            async with self.redis.pipeline(transaction=True) as pipe:
                try:
                    await pipe.watch(clave)  # desde acá, si alguien escribe la clave, EXEC falla
                    datos = await pipe.hgetall(clave)
                    if not datos:
                        raise NotFoundError(f"No existe el run {run_id} (o venció su TTL).")
                    actual = _de_hash(RunRecord, datos)
                    cambios = {**calcular(actual), "updated_at": utcnow()}
                    nuevo = actual.model_copy(update=cambios)
                    pipe.multi()
                    pipe.hset(clave, mapping=_a_hash(nuevo.model_dump(mode="json", include=set(cambios))))
                    pipe.expire(clave, self.ttl)
                    if actual.status is not nuevo.status:
                        pipe.srem(self.status_key(actual.status), run_id)
                        pipe.sadd(self.status_key(nuevo.status), run_id)
                        self._reflejar_en_thread(pipe, nuevo)
                    await pipe.execute()
                    return nuevo
                except WatchError:
                    logger.debug("Conflicto concurrente al actualizar %s: se reintenta", run_id)
        raise StorageError(f"No se pudo actualizar el run {run_id} (demasiados conflictos concurrentes).")

    def _reflejar_en_thread(self, pipe: Any, run: RunRecord) -> None:
        """El thread muestra el estado de su último run; al terminar, se libera el slot activo."""
        campos: dict[str, Any] = {"last_status": run.status.value, "updated_at": run.updated_at}
        if run.status in TERMINAL_STATUSES:
            campos["active_run_id"] = None
            # Una comparación no trae licitacion_id: los pliegos salen de las citas del resultado.
            pliegos = pliegos_del_resultado(run.result)
            if pliegos:
                pipe.sadd(self.licitaciones_key(run.thread_id), *pliegos)
                pipe.expire(self.licitaciones_key(run.thread_id), self.ttl)
        pipe.hset(self.thread_key(run.thread_id), mapping=_a_hash(campos))
        pipe.zadd(THREADS_INDEX, {run.thread_id: run.updated_at.timestamp()}, xx=True)

    # ======================================================================
    # Cola y leases
    # ======================================================================
    async def enqueue(self, run_id: str) -> None:
        await self.redis.lpush(QUEUE_KEY, run_id)

    async def dequeue(self) -> str | None:
        """BRPOP que espera REDIS_BLOCK_TIMEOUT_S (2 s), MENOS que el socket_timeout de
        redis-py (5 s): si esperara más, redis-py cortaría con "Timeout reading from ...".
        El llamador repite en un bucle; el timeout corto también le permite ver a tiempo
        la orden de apagado."""
        resultado = await self.redis.brpop([QUEUE_KEY], timeout=self.block_timeout_s)
        return resultado[1] if resultado else None

    async def queue_length(self) -> int:
        return int(await self.redis.llen(QUEUE_KEY))

    async def acquire_lease(self, run_id: str, owner: str, ttl_seconds: int) -> bool:
        """SET NX EX: si un run llega dos veces a la cola (p. ej. por la recuperación tras un
        reinicio), lo procesa UN solo worker. Si el worker muere, el lease vence solo."""
        return bool(await self.redis.set(f"lease:run:{run_id}", owner, nx=True, ex=ttl_seconds))

    async def has_lease(self, run_id: str) -> bool:
        return bool(await self.redis.exists(f"lease:run:{run_id}"))

    async def release_lease(self, run_id: str, owner: str) -> None:
        clave = f"lease:run:{run_id}"
        if await self.redis.get(clave) == owner:  # si venció y lo tomó otro, no se toca
            await self.redis.delete(clave)


class RateLimiter:
    """Ventana fija por minuto en Redis (INCR + EXPIRE): compartida entre réplicas de la API."""

    def __init__(self, redis: Redis, *, limit: int, window_s: int = 60) -> None:
        self.redis: Any = redis
        self.limit = limit
        self.window_s = window_s

    async def hit(self, key: str) -> tuple[bool, int]:
        """Registra un pedido. Devuelve (permitido, segundos hasta que se libera la ventana)."""
        ventana = int(time.time() // self.window_s)
        clave = f"ratelimit:{key}:{ventana}"
        async with self.redis.pipeline(transaction=True) as pipe:
            pipe.incr(clave)
            pipe.expire(clave, self.window_s + 1)
            cuenta, _ = await pipe.execute()
        restante = self.window_s - int(time.time() % self.window_s)
        return int(cuenta) <= self.limit, restante
