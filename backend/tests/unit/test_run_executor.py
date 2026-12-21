"""Worker: ejecución de runs de punta a punta con fakeredis y LLMs simulados.

Cubre el HITL por la cola (pausa -> aprobación -> reanudación), los eventos publicados,
FAILED ante cualquier excepción (LLM, timeout, recursion limit, vector store caído) con
la traza en ERROR, la cancelación, la recuperación tras un reinicio y el pool de workers.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from typing import Any

import pytest
from langchain_core.messages import AIMessage
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from backend.core.config import Settings
from backend.core.errors import ConfigError
from backend.domain.runs import ApprovalDecision, RunStatus
from backend.services.run_executor import (
    WorkerPool,
    fail_run,
    prepare_input,
    process_run,
    recover_runs,
    summarize_result,
)
from backend.services.run_service import RunService
from backend.services.runtime import Runtime
from backend.tests.agent_fakes import LID, RESPUESTA_OK, FakeLLM, llms_escenario, supervisor_guionado
from backend.tests.runtime_fakes import fake_runtime_factory, service_settings

PREGUNTA = "¿Nos conviene presentarnos a esta licitación?"
_EXPORTER = InMemorySpanExporter()


@pytest.fixture(scope="module", autouse=True)
def _spans() -> None:
    # El TracerProvider global se fija una sola vez por proceso: los spans quedan en memoria.
    if not isinstance(trace.get_tracer_provider(), TracerProvider):
        proveedor = TracerProvider()
        proveedor.add_span_processor(SimpleSpanProcessor(_EXPORTER))
        trace.set_tracer_provider(proveedor)


@pytest.fixture
def s(make_settings: Callable[..., Settings]) -> Settings:
    return service_settings(make_settings)


async def _runtime(settings: Settings, **kwargs: Any) -> AsyncIterator[Runtime]:
    async with fake_runtime_factory(**kwargs)(settings) as rt:
        yield rt


@pytest.fixture
async def rt(s: Settings) -> AsyncIterator[Runtime]:
    async for runtime in _runtime(s):
        yield runtime


async def _encolar(rt: Runtime, mensaje: str = PREGUNTA, **kwargs: Any) -> str:
    servicio = RunService(rt)
    thread = await servicio.create_thread()
    run, _ = await servicio.create_run(thread.thread_id, mensaje, licitacion_id=kwargs.pop("lid", LID), **kwargs)
    assert await rt.store.dequeue() == run.run_id  # lo que haría el loop del worker
    return run.run_id


async def _procesar(rt: Runtime, run_id: str) -> Any:
    await process_run(run_id, rt, "w-test")
    return await rt.store.get_run(run_id)


def _tipos(eventos: list[Any]) -> list[str]:
    return [e.type for e in eventos]


# --- camino feliz con HITL por la cola ------------------------------------------------
async def test_run_completo_con_aprobacion_por_la_cola(rt: Runtime) -> None:
    run_id = await _encolar(rt)
    pausado = await _procesar(rt, run_id)
    assert pausado.status is RunStatus.AWAITING_APPROVAL and pausado.attempts == 1
    assert pausado.pending_action["fase"] == "accion" and pausado.pending_action["interrupt_id"]
    assert pausado.usage.llm_calls > 0 and pausado.trace_id and pausado.estimated_cost_usd
    # Mientras espera registrar la oportunidad, el dictamen ya está a la vista de quien aprueba.
    assert pausado.final_answer == RESPUESTA_OK and pausado.result["eligibility"]["licitacion_id"] == LID

    eventos = await rt.bus.read(run_id)
    tipos = _tipos(eventos)
    assert tipos[0] == "run.started" and tipos[-1] == "hitl.required"
    assert {"agent.started", "agent.finished", "tool.called", "tool.result", "token", "citation"} <= set(tipos)
    assert all(e.run_id == run_id for e in eventos)  # el worker agrega el run_id a los eventos custom
    hitl = eventos[-1]
    assert hitl.action == "registrar_oportunidad" and hitl.payload["accion"]["licitacion_id"] == LID
    assert "".join(e.text for e in eventos if e.type == "token") == RESPUESTA_OK  # sin duplicar la salida del nodo

    servicio = RunService(rt)
    await servicio.approve(run_id, ApprovalDecision(approved=True, approver="ana.perez", responsable="juan.diaz"))
    assert await rt.store.dequeue() == run_id
    final = await _procesar(rt, run_id)
    assert final.status is RunStatus.DONE and final.attempts == 2 and final.resume_decision is None
    assert final.final_answer == RESPUESTA_OK and final.pending_action is None
    assert final.result["executed_action"]["responsable"] == "juan.diaz"
    assert final.result["validation"]["passed"] and final.result["eligibility"]["recomendacion"] == "PRESENTARSE"
    assert [o.licitacion_id for o in await rt.crm.listar()] == [LID] if rt.crm else False
    nuevos = _tipos(await rt.bus.read(run_id, eventos[-1].id or "0-0"))
    assert nuevos[0] == "run.started" and nuevos[-1] == "run.completed"
    # Historial desde el checkpoint: pregunta + respuesta final.
    thread, mensajes = await servicio.thread_history(final.thread_id)
    assert [(m["role"], m["run_id"]) for m in mensajes] == [("user", run_id), ("assistant", run_id)]
    assert thread.last_status is RunStatus.DONE and thread.active_run_id is None


async def test_rechazar_la_accion_termina_rejected(rt: Runtime) -> None:
    run_id = await _encolar(rt)
    await _procesar(rt, run_id)
    await RunService(rt).approve(run_id, ApprovalDecision(approved=False, approver="ana.perez"))
    final = await _procesar(rt, run_id)
    assert final.status is RunStatus.REJECTED and final.result["rejected"] and rt.crm is not None
    assert await rt.crm.listar() == []


async def test_pausa_de_presupuesto(make_settings: Callable[..., Settings]) -> None:
    async for rt in _runtime(service_settings(make_settings, hitl_cost_threshold_usd=0.05)):
        run_id = await _encolar(rt)
        pausado = await _procesar(rt, run_id)
        assert pausado.pending_action["fase"] == "presupuesto" and pausado.estimated_cost_usd > 0.05
        evento = (await rt.bus.read(run_id))[-1]
        assert evento.type == "hitl.required" and evento.action == "aprobar_presupuesto"
        assert pausado.usage.llm_calls == 0  # ningún agente gastó antes de aprobar
        assert pausado.result is None and pausado.final_answer is None  # todavía no hay dictamen
        await RunService(rt).approve(run_id, ApprovalDecision(approved=False, approver="ana.perez"))
        final = await _procesar(rt, run_id)
        assert final.status is RunStatus.REJECTED and final.final_answer.startswith("Ejecución cancelada")


async def test_fuera_de_alcance_termina_done(make_settings: Callable[..., Settings]) -> None:
    llms = llms_escenario(supervisor=supervisor_guionado(["finish"], fuera_de_alcance=True))
    async for rt in _runtime(service_settings(make_settings), llms=llms):
        final = await _procesar(rt, await _encolar(rt, "¿Quién ganó el mundial de 1986?", lid=None))
        assert final.status is RunStatus.DONE and final.result["out_of_scope"]


# --- FAILED ante cualquier excepción ---------------------------------------------------
def _span_raiz_en_error(run_id: str) -> bool:
    for span in _EXPORTER.get_finished_spans():
        if span.name == "run.execute" and (span.attributes or {}).get("run.id") == run_id:
            return span.status.status_code is StatusCode.ERROR
    return False


async def test_error_del_llm_termina_en_failed_con_la_traza_en_error(make_settings: Callable[..., Settings]) -> None:
    def roto(mensajes: Any) -> Any:
        raise ConnectionError("Anthropic no responde")

    llms = replace(llms_escenario(), researcher=FakeLLM(responder=roto))
    async for rt in _runtime(service_settings(make_settings), llms=llms):
        run_id = await _encolar(rt)
        final = await _procesar(rt, run_id)
        assert final.status is RunStatus.FAILED and final.error.type == "connection_error"
        assert _tipos(await rt.bus.read(run_id))[-1] == "run.failed"
        assert _span_raiz_en_error(run_id)
        assert (await rt.store.get_thread(final.thread_id)).active_run_id is None  # el thread queda libre


async def test_vector_store_caido_termina_en_failed(rt: Runtime) -> None:
    run_id = await _encolar(rt, fault="vector_store")
    final = await _procesar(rt, run_id)
    assert final.status is RunStatus.FAILED and final.error.type == "vector_store_error"
    assert "falla inyectada" in final.error.message and _span_raiz_en_error(run_id)


async def test_timeout_global(make_settings: Callable[..., Settings]) -> None:
    class Colgado(FakeLLM):  # un LLM que no responde nunca (red caída sin timeout propio)
        async def _agenerate(self, *args: Any, **kwargs: Any) -> Any:
            await asyncio.sleep(5)
            return self._generate(*args, **kwargs)

    llms = replace(llms_escenario(), synthesizer=Colgado(responder=lambda m: AIMessage(content=RESPUESTA_OK)))
    async for rt in _runtime(service_settings(make_settings, run_timeout_s=0.3), llms=llms):
        final = await _procesar(rt, await _encolar(rt))
        assert final.status is RunStatus.FAILED and final.error.type == "run_timeout"


async def test_recursion_limit(make_settings: Callable[..., Settings]) -> None:
    async for rt in _runtime(service_settings(make_settings, recursion_limit=3)):
        final = await _procesar(rt, await _encolar(rt))
        assert final.status is RunStatus.FAILED and final.error.type == "recursion_limit"


async def test_sin_api_key_falla_claro_sin_ejecutar(rt: Runtime) -> None:
    rt.llm_error = ConfigError("Falta ANTHROPIC_API_KEY en el .env.")
    final = await _procesar(rt, await _encolar(rt))
    assert final.status is RunStatus.FAILED and final.error.type == "config_error" and final.attempts == 0


async def test_fallar_un_run_ya_cancelado_no_lo_toca(rt: Runtime) -> None:
    run_id = await _encolar(rt)
    run = await RunService(rt).cancel(run_id)
    await fail_run(rt, run, RuntimeError("tarde"))
    assert (await rt.store.get_run(run_id)).status is RunStatus.CANCELLED


# --- cancelación, recuperación y pool ---------------------------------------------------
async def test_cancelar_durante_la_ejecucion(rt: Runtime) -> None:
    run_id = await _encolar(rt)
    original = rt.bus.publish

    async def publicar_y_cancelar(evento: Any) -> str:
        if evento.type == "agent.finished" and evento.agent == "research":
            await RunService(rt).cancel(run_id)  # el usuario cancela mientras corre
        return await original(evento)

    rt.bus.publish = publicar_y_cancelar  # type: ignore[method-assign]
    final = await _procesar(rt, run_id)
    assert final.status is RunStatus.CANCELLED and final.final_answer is None
    agentes = [e.agent for e in await rt.bus.read(run_id) if e.type == "agent.started"]
    assert "synthesizer" not in agentes  # cortó en el siguiente paso del grafo


async def test_cancelar_en_pending_no_se_ejecuta(rt: Runtime) -> None:
    run_id = await _encolar(rt)
    await RunService(rt).cancel(run_id)
    final = await _procesar(rt, run_id)
    assert final.status is RunStatus.CANCELLED and final.attempts == 0


async def test_recuperacion_tras_un_reinicio(rt: Runtime) -> None:
    run_id = await _encolar(rt)
    # Simula un worker que murió: el run quedó RUNNING, sin lease y fuera de la cola.
    await rt.store.transition(run_id, RunStatus.RUNNING, attempts=1)
    assert await recover_runs(rt) == [run_id]
    assert (await rt.store.get_run(run_id)).status is RunStatus.PENDING
    assert await rt.store.dequeue() == run_id
    final = await _procesar(rt, run_id)
    assert final.status is RunStatus.AWAITING_APPROVAL and final.attempts == 2


async def test_recuperacion_respeta_el_lease_de_otro_worker(rt: Runtime) -> None:
    run_id = await _encolar(rt)
    await rt.store.transition(run_id, RunStatus.RUNNING)
    await rt.store.acquire_lease(run_id, "otro-proceso", 60)
    assert await recover_runs(rt) == []
    assert not await rt.store.acquire_lease(run_id, "w-test", 60)
    await process_run(run_id, rt, "w-test")  # sin el lease no hace nada
    assert (await rt.store.get_run(run_id)).status is RunStatus.RUNNING


async def test_preparar_entrada_retoma_desde_el_checkpoint(rt: Runtime) -> None:
    run_id = await _encolar(rt)
    pausado = await _procesar(rt, run_id)
    from backend.agents.graph import run_config

    config = run_config(pausado.thread_id, rt.settings)
    assert (await prepare_input(rt.graph, config, pausado))[0] == "none"  # pausa sin decisión
    decidido = pausado.model_copy(update={"resume_decision": ApprovalDecision(approved=True, approver="x")})
    assert (await prepare_input(rt.graph, config, decidido))[0] == "resume"
    otro = pausado.model_copy(update={"pending_action": None, "message": "otra pregunta", "attempts": 1})
    assert (await prepare_input(rt.graph, config, otro))[0] == "new"  # la entrada nueva descarta la pausa vieja


async def test_pool_de_workers_procesa_la_cola_y_se_apaga(rt: Runtime) -> None:
    servicio = RunService(rt)
    thread = await servicio.create_thread()
    run, _ = await servicio.create_run(thread.thread_id, PREGUNTA, licitacion_id=LID)
    pool = WorkerPool(rt, 2, prefix="t")
    pool.start()
    try:
        for _ in range(200):
            if (await rt.store.get_status(run.run_id)) is RunStatus.AWAITING_APPROVAL:
                break
            await asyncio.sleep(0.05)
        assert pool.alive == 2
    finally:
        await pool.stop(grace_s=2)
    assert pool.alive == 0 and (await rt.store.get_status(run.run_id)) is RunStatus.AWAITING_APPROVAL


def test_resumen_de_un_estado_vacio() -> None:
    resumen = summarize_result({})
    assert resumen["requirements"] is None and resumen["validation"]["passed"] is False


async def test_proceso_worker_separado_arranca_recupera_y_se_apaga(
    make_settings: Callable[..., Settings], monkeypatch: pytest.MonkeyPatch
) -> None:
    import backend.worker.worker as modulo

    s = service_settings(make_settings, worker_concurrency=1, shutdown_grace_s=1)
    fabrica = fake_runtime_factory()
    abiertos: list[Runtime] = []
    abierto = asyncio.Event()

    def abrir(settings: Settings) -> Any:
        cm = fabrica(settings)

        class Registro:
            async def __aenter__(self) -> Runtime:
                rt = await cm.__aenter__()
                abiertos.append(rt)
                abierto.set()
                return rt

            async def __aexit__(self, *exc: Any) -> None:
                await cm.__aexit__(*exc)

        return Registro()

    monkeypatch.setattr(modulo, "open_runtime", abrir)
    parar = asyncio.Event()
    tarea = asyncio.create_task(modulo.run_worker(s, stop=parar))
    await asyncio.wait_for(abierto.wait(), 5)
    servicio = RunService(abiertos[0])
    thread = await servicio.create_thread()
    run, _ = await servicio.create_run(thread.thread_id, PREGUNTA, licitacion_id=LID)
    for _ in range(200):
        if await abiertos[0].store.get_status(run.run_id) is RunStatus.AWAITING_APPROVAL:
            break
        await asyncio.sleep(0.05)
    parar.set()
    await asyncio.wait_for(tarea, 5)
    assert await abiertos[0].store.get_status(run.run_id) is RunStatus.AWAITING_APPROVAL
