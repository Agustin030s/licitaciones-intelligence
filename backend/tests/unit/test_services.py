"""Job store, event bus, rate limit y chequeo de módulos de Redis (con fakeredis)."""

from __future__ import annotations

import asyncio
from typing import Any

import fakeredis
import pytest
from redis.exceptions import ResponseError

from backend.core.errors import ConflictError, InvalidTransitionError, NotFoundError
from backend.domain.runs import AgentStarted, RunCompleted, RunStatus, TokenDelta
from backend.services.event_bus import STREAM_START, EventBus, InvalidEventIdError, validate_event_id
from backend.services.job_store import JobStore, RateLimiter
from backend.services.redis_client import check_redis_modules


@pytest.fixture
def redis() -> Any:
    return fakeredis.FakeAsyncRedis(decode_responses=True)


@pytest.fixture
def store(redis: Any) -> JobStore:
    return JobStore(redis, ttl_seconds=3600, block_timeout_s=0.05)


@pytest.fixture
def bus(redis: Any) -> EventBus:
    return EventBus(redis, maxlen=1000, ttl_seconds=3600, block_timeout_s=0.05)


# --- threads y runs -------------------------------------------------------------------
async def test_crear_y_listar_threads(store: JobStore) -> None:
    a = await store.create_thread("Primera")
    b = await store.create_thread()
    threads, total = await store.list_threads(limit=10)
    assert total == 2 and [t.thread_id for t in threads] == [b.thread_id, a.thread_id]  # más reciente primero
    with pytest.raises(NotFoundError):
        await store.get_thread("thr_inexistente")


async def test_crear_run_lo_encola_y_actualiza_el_thread(store: JobStore) -> None:
    thread = await store.create_thread()
    run, creado = await store.create_run(thread.thread_id, "¿Qué garantía pide el pliego de prueba?", request_id="rq1")
    assert creado and run.status is RunStatus.PENDING and run.run_id.startswith("run_")
    assert await store.dequeue() == run.run_id
    t = await store.get_thread(thread.thread_id)
    assert (t.run_count, t.active_run_id, t.last_status) == (1, run.run_id, RunStatus.PENDING)
    assert t.title == "¿Qué garantía pide el pliego de prueba?"  # el primer mensaje nombra al thread
    assert await store.thread_run_ids(thread.thread_id) == [run.run_id]
    with pytest.raises(NotFoundError):
        await store.create_run("thr_inexistente", "hola hola")


async def test_idempotency_key_no_duplica(store: JobStore) -> None:
    thread = await store.create_thread()
    a, creado_a = await store.create_run(thread.thread_id, "pregunta uno", idempotency_key="key-12345678")
    b, creado_b = await store.create_run(thread.thread_id, "pregunta uno", idempotency_key="key-12345678")
    assert creado_a and not creado_b and a.run_id == b.run_id
    assert await store.queue_length() == 1


async def test_un_solo_run_activo_por_thread(store: JobStore) -> None:
    thread = await store.create_thread()
    run, _ = await store.create_run(thread.thread_id, "pregunta uno", idempotency_key="key-aaaaaaaa")
    with pytest.raises(ConflictError) as error:
        await store.create_run(thread.thread_id, "pregunta dos", idempotency_key="key-bbbbbbbb")
    assert error.value.details["active_run_id"] == run.run_id
    assert await store.redis.get(f"idem:{thread.thread_id}:key-bbbbbbbb") is None  # la key no quedó colgada
    await store.transition(run.run_id, RunStatus.RUNNING)
    await store.transition(run.run_id, RunStatus.DONE, final_answer="ok")
    assert (await store.get_thread(thread.thread_id)).active_run_id is None
    otro, creado = await store.create_run(thread.thread_id, "pregunta dos")
    assert creado and otro.run_id != run.run_id


async def test_transiciones_validas_e_invalidas(store: JobStore) -> None:
    thread = await store.create_thread()
    run, _ = await store.create_run(thread.thread_id, "pregunta uno")
    corriendo = await store.transition(run.run_id, RunStatus.RUNNING, attempts=1)
    assert corriendo.started_at is not None and corriendo.attempts == 1
    assert await store.ids_in_status(RunStatus.RUNNING) == [run.run_id]
    assert await store.get_status(run.run_id) is RunStatus.RUNNING
    with pytest.raises(InvalidTransitionError):  # RUNNING -> RUNNING no existe
        await store.transition(run.run_id, RunStatus.RUNNING)
    with pytest.raises(InvalidTransitionError):  # válida en general, pero no desde RUNNING
        await store.transition(run.run_id, RunStatus.PENDING, expect={RunStatus.AWAITING_APPROVAL})
    hecho = await store.transition(run.run_id, RunStatus.DONE)
    assert hecho.finished_at is not None and await store.ids_in_status(RunStatus.RUNNING) == []
    with pytest.raises(InvalidTransitionError):  # un estado final no se mueve
        await store.transition(run.run_id, RunStatus.RUNNING)
    actualizado = await store.update(run.run_id, trace_id="abc")
    assert actualizado.trace_id == "abc" and actualizado.status is RunStatus.DONE
    with pytest.raises(NotFoundError):
        await store.get_run("run_inexistente")


async def test_dos_aprobaciones_simultaneas_gana_una(store: JobStore) -> None:
    thread = await store.create_thread()
    run, _ = await store.create_run(thread.thread_id, "pregunta uno")
    await store.transition(run.run_id, RunStatus.RUNNING)
    await store.transition(run.run_id, RunStatus.AWAITING_APPROVAL)
    resultados = await asyncio.gather(
        *(store.transition(run.run_id, RunStatus.PENDING, expect={RunStatus.AWAITING_APPROVAL}) for _ in range(2)),
        return_exceptions=True,
    )
    assert sum(isinstance(r, InvalidTransitionError) for r in resultados) == 1


async def test_leases_y_cola(store: JobStore) -> None:
    assert await store.acquire_lease("run_x", "w1", 60)
    assert not await store.acquire_lease("run_x", "w2", 60)
    await store.release_lease("run_x", "w2")  # no es el dueño: no lo libera
    assert await store.has_lease("run_x")
    await store.release_lease("run_x", "w1")
    assert not await store.has_lease("run_x")
    assert await store.dequeue() is None  # cola vacía: vuelve tras el timeout corto


async def test_rate_limiter(redis: Any) -> None:
    limiter = RateLimiter(redis, limit=2)
    assert (await limiter.hit("ip"))[0] and (await limiter.hit("ip"))[0]
    permitido, espera = await limiter.hit("ip")
    assert not permitido and 0 < espera <= 60
    assert (await limiter.hit("otra-ip"))[0]


# --- event bus --------------------------------------------------------------------------
async def test_publicar_leer_y_reanudar_desde_un_id(bus: EventBus) -> None:
    ids = [
        await bus.publish(AgentStarted(run_id="run_1", agent="research")),
        await bus.publish(TokenDelta(run_id="run_1", text="Hola")),
        await bus.publish(RunCompleted(run_id="run_1", status=RunStatus.DONE, final_answer="Hola")),
    ]
    todos = await bus.read("run_1")
    assert [e.type for e in todos] == ["agent.started", "token", "run.completed"] and [e.id for e in todos] == ids
    assert [e.type for e in await bus.read("run_1", ids[0])] == ["token", "run.completed"]  # exclusivo
    recibidos = [e async for e in bus.subscribe("run_1", ids[1])]  # Last-Event-ID = el token
    assert [e.type for e in recibidos if e] == ["run.completed"]


async def test_suscripcion_en_vivo_con_heartbeat(bus: EventBus) -> None:
    async def productor() -> None:
        await asyncio.sleep(0.3)
        await bus.publish(RunCompleted(run_id="run_2", status=RunStatus.DONE))

    tarea = asyncio.create_task(productor())
    recibidos = [e async for e in bus.subscribe("run_2", heartbeat_s=0.1)]
    await tarea
    assert None in recibidos  # hubo heartbeats mientras no había eventos
    assert recibidos[-1] is not None and recibidos[-1].type == "run.completed"


async def test_suscripcion_corta_si_el_run_termino_sin_evento_de_cierre(bus: EventBus) -> None:
    await bus.publish(AgentStarted(run_id="run_3", agent="research"))

    async def terminado() -> bool:
        return True

    recibidos = [e async for e in bus.subscribe("run_3", heartbeat_s=10, is_finished=terminado)]
    assert [e.type for e in recibidos if e] == ["agent.started"]


def test_last_event_id_valido() -> None:
    assert validate_event_id(None) == STREAM_START and validate_event_id(" 17-0 ") == "17-0"
    with pytest.raises(InvalidEventIdError):
        validate_event_id("17; DROP")


# --- módulos de Redis ----------------------------------------------------------------------
async def test_modulos_por_module_list() -> None:
    class Redis8:
        async def module_list(self) -> list[dict[str, Any]]:
            return [{"name": "ReJSON", "ver": 80000}, {"name": "search", "ver": 80000}]

    assert (await check_redis_modules(Redis8())).ok


async def test_modulos_faltantes_dan_un_mensaje_claro(redis: Any) -> None:
    # fakeredis: sin MODULE LIST, con JSON y sin FT.* -> falta RediSearch.
    resultado = await check_redis_modules(redis)
    assert not resultado.ok and resultado.missing == ["RediSearch"]
    assert "redis:8" in resultado.detail and "CHECKPOINTER=sqlite" in resultado.detail


async def test_modulos_por_prueba_funcional() -> None:
    class Gestionado:
        async def module_list(self) -> Any:
            raise ResponseError("unknown command 'module'")

        async def execute_command(self, *args: Any) -> Any:
            return "OK"

        async def delete(self, *args: Any) -> int:
            return 1

    assert (await check_redis_modules(Gestionado())).ok


async def test_el_thread_junta_sus_licitaciones(store: JobStore) -> None:
    """La barra lateral nombra la conversación por su licitación: la acotada al crear el run y,
    en una comparación (sin licitacion_id), los pliegos citados en el resultado."""
    thread = await store.create_thread()
    run, _ = await store.create_run(thread.thread_id, "¿Conviene?", licitacion_id="pliego-inpi-2026-101-0006")
    guardado = await store.get_thread(thread.thread_id)
    assert guardado.licitacion_ids == ["pliego-inpi-2026-101-0006"] and guardado.first_message == "¿Conviene?"
    await store.transition(run.run_id, RunStatus.RUNNING)
    await store.transition(run.run_id, RunStatus.DONE)

    otro, _ = await store.create_run(thread.thread_id, "Compará garantías")
    await store.transition(otro.run_id, RunStatus.RUNNING)
    fuentes = ["[pliego-anses-2025-63-0003 p.4]", "[pliego-pna-2025-39-0019 p.2]", "[compendio-onc-2023 p.86]"]
    await store.transition(otro.run_id, RunStatus.DONE, result={"licitacion_id": None, "sources": fuentes})
    [listado], _ = await store.list_threads()
    assert listado.licitacion_ids == [
        "pliego-anses-2025-63-0003",
        "pliego-inpi-2026-101-0006",
        "pliego-pna-2025-39-0019",
    ]
