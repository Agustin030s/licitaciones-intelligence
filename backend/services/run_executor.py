"""Ejecución de runs: consume la cola, corre el grafo, publica los eventos y guarda el resultado.

Vive en services/ porque lo usan DOS procesos: los workers in-process que arranca la
API (lifespan) y el worker separado (backend/worker/worker.py). La API no importa el
grafo: solo arranca y detiene el WorkerPool.

Patrón productor/consumidor: la API encola (LPUSH runs:queue) y responde 202 al
instante; los workers hacen BRPOP, ejecutan y escriben. Dos modos con la MISMA lógica:
1. In-process: WORKER_CONCURRENCY tareas asyncio dentro del proceso de la API
   (arrancan y se apagan con el lifespan).
2. Proceso separado: `python -m backend.worker.worker` (servicio `worker` del compose),
   para escalar la API y los workers por separado.

Garantías:
- TODA excepción (LLM, Redis, vector store, GraphRecursionError, timeout global) termina
  en FAILED con tipo y mensaje, publica `run.failed` y deja el span en ERROR. Ningún
  cliente queda esperando para siempre.
- Al arrancar se reencolan los runs que quedaron RUNNING (el proceso murió en el medio):
  el grafo retoma desde su último checkpoint, sin repetir los nodos ya terminados.
- Al apagarse, deja de tomar runs y espera a los que están en curso (SHUTDOWN_GRACE_S).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from typing import Any

from langchain_core.callbacks import UsageMetadataCallbackHandler
from langchain_core.messages import AIMessage, AIMessageChunk
from langchain_core.outputs import LLMResult
from langgraph.types import Command

from backend.agents.graph import run_config
from backend.agents.state import (
    calculos_de,
    del_turno,
    informe_vigente,
    licitacion_objetivo,
    requisitos_vigentes,
)
from backend.agents.validation import answer_id
from backend.core.errors import InvalidTransitionError, describe_exception
from backend.core.logging_setup import log_context
from backend.core.observability import (
    add_usage,
    current_trace_id,
    mark_error,
    run_attributes,
    run_context,
    traced,
    tracer,
)
from backend.domain.runs import (
    TERMINAL_STATUSES,
    ErrorInfo,
    HitlRequired,
    RunCompleted,
    RunFailed,
    RunRecord,
    RunStarted,
    RunStatus,
    TokenDelta,
    Usage,
    parse_event,
)
from backend.services.runtime import Runtime, fault_var

logger = logging.getLogger(__name__)

STREAM_MODES = ["updates", "messages", "custom"]
# Nodo cuyos tokens se reenvían como eventos `token` (la respuesta que lee el usuario).
NODO_RESPUESTA = "synthesizer"


class RunCancelled(Exception):
    """El run se canceló (POST /cancel) mientras el worker lo ejecutaba."""


class UsageTracker(UsageMetadataCallbackHandler):
    """Tokens reales por modelo (de TODAS las llamadas al LLM) + cantidad de llamadas."""

    def __init__(self) -> None:
        super().__init__()
        self.calls = 0

    def on_llm_end(self, response: LLMResult, **kwargs: Any) -> None:
        self.calls += 1
        super().on_llm_end(response, **kwargs)


# ---------------------------------------------------------------------------
# Resultado y errores
# ---------------------------------------------------------------------------
def summarize_result(valores: Mapping[str, Any]) -> dict[str, Any]:
    """Lo que ve el cliente en `result`: los artefactos estructurados del turno."""
    lid = licitacion_objetivo(valores)
    req = requisitos_vigentes(valores, lid)
    informe = informe_vigente(valores, lid)
    respuesta = valores.get("final_answer")
    v = valores.get("validation")
    contribuciones = del_turno(valores, valores.get("contributions") or [])
    agentes: list[str] = []
    for c in contribuciones:
        if c.agent not in agentes:
            agentes.append(c.agent)
    costo = valores.get("cost_estimate")
    accion = valores.get("executed_action")
    return {
        "licitacion_id": lid,
        "requirements": req.model_dump(mode="json") if req else None,
        "eligibility": informe.model_dump(mode="json") if informe else None,
        "calculations": [c.model_dump(mode="json") for c in calculos_de(valores, lid)],
        "sources": sorted({f"[{s.doc_id} p.{s.page}]" for s in del_turno(valores, valores.get("sources") or [])}),
        "validation": {
            "passed": bool(v and v.passed and v.answer_id == answer_id(respuesta)),
            "scores": v.scores if v else {},
            "issues": v.issues if v else [],
        },
        "agents": agentes,
        "supervisor_steps": valores.get("step_count", 0),
        "revisions": valores.get("revision_counts") or {},
        "warnings": [n for c in contribuciones for n in c.data.get("notas") or [] if "ADVERTENCIA" in n],
        "out_of_scope": bool(valores.get("out_of_scope")),
        "cost_estimate": costo.model_dump(mode="json") if costo else None,
        "executed_action": accion.model_dump(mode="json") if accion else None,
        "rejected": bool(valores.get("rejected")),
    }


def error_info(exc: BaseException) -> ErrorInfo:
    """Tipo + mensaje claro. Nunca un traceback ni un secreto hacia el cliente."""
    codigo, mensaje = describe_exception(exc)
    return ErrorInfo(type=codigo, message=mensaje)


# ---------------------------------------------------------------------------
# Ejecución de un tramo
# ---------------------------------------------------------------------------
@traced("worker.prepare_input")
async def prepare_input(graph: Any, config: dict[str, Any], run: RunRecord) -> tuple[str, Any]:
    """Decide desde dónde arrancar MIRANDO EL CHECKPOINT (la fuente de verdad):

    - "resume":   hay una pausa y la decisión de ESTE run para ESA pausa -> Command(resume=...).
    - "none":     hay una pausa de este run sin decisión todavía (reencolado de más, o el
                  worker murió justo después de pausar) -> se vuelve a AWAITING_APPROVAL.
    - "continue": recuperación tras un reinicio: el grafo de este turno quedó a mitad de
                  camino -> None retoma desde el último checkpoint sin repetir nodos.
    - "new":      un turno nuevo. Si había una pausa de un run anterior (cancelado), la
                  entrada nueva la descarta: LangGraph arranca otra vez desde START.
    """
    from backend.agents.state import initial_input

    snapshot = await graph.aget_state(config)
    pendiente_id = (run.pending_action or {}).get("interrupt_id")
    if snapshot.interrupts:
        actual = snapshot.interrupts[0]
        if pendiente_id == actual.id:
            if run.resume_decision is not None:
                return "resume", Command(resume=run.resume_decision.model_dump(mode="json"))
            return "none", None
    # Recuperación: el mismo run ya había empezado este turno (el worker murió en el medio,
    # también después de reanudar). Se reconoce porque el turno del checkpoint es su mensaje.
    mismo_turno = run.attempts > 1 and (snapshot.values or {}).get("task") == run.message
    if mismo_turno:
        return ("continue", None) if snapshot.next else ("none", None)
    return "new", initial_input(run.message, run.licitacion_id, run.as_of_date)


async def _publicar_chunk(rt: Runtime, run: RunRecord, modo: str, chunk: Any, span: Any) -> None:
    """Traduce un chunk de astream(stream_mode=[...]) a RunEvents tipados y los publica."""
    if modo == "custom" and isinstance(chunk, dict):
        try:
            evento = parse_event({**chunk, "run_id": run.run_id})
        except ValueError:
            logger.debug("Evento custom desconocido ignorado: %s", chunk.get("type"))
            return
        await rt.bus.publish(evento)
    elif modo == "messages":
        mensaje, meta = chunk
        # Solo lo que GENERA el LLM del sintetizador: los AIMessageChunk (streaming real) o el
        # mensaje completo de un modelo sin streaming. La salida del nodo (AIMessage con
        # name="synthesizer") repite el mismo texto: se descarta para no duplicarlo.
        if meta.get("langgraph_node") != NODO_RESPUESTA:
            return
        es_token = isinstance(mensaje, AIMessageChunk) or (isinstance(mensaje, AIMessage) and not mensaje.name)
        texto = mensaje.text if es_token else ""
        if texto:
            await rt.bus.publish(TokenDelta(run_id=run.run_id, text=texto))
    elif modo == "updates":
        for nodo in chunk:
            if nodo != "__interrupt__":
                span.add_event("node", {"name": nodo})
        # Entre nodos se revisa si cancelaron el run (un HGET: barato).
        if await rt.store.get_status(run.run_id) is RunStatus.CANCELLED:
            raise RunCancelled(run.run_id)


async def execute_segment(run: RunRecord, rt: Runtime, worker: str) -> None:
    """Corre el grafo hasta la próxima pausa o hasta el final, y guarda el resultado.

    `run.execute` es el span RAÍZ: nodos, LLM, herramientas y escrituras en Redis cuelgan
    de él. Un run con HITL tiene dos tramos (dos trazas) unidos por session.id = thread_id.
    """
    s = rt.settings
    uso = UsageTracker()
    config: dict[str, Any] = {
        **run_config(run.thread_id, s),
        "callbacks": [uso],
        "metadata": {"run_id": run.run_id, "request_id": run.request_id, "attempt": run.attempts},
        "run_name": "licitaciones-intelligence",
    }
    metadata = {
        "run_id": run.run_id,
        "request_id": run.request_id,
        "attempt": run.attempts,
        "worker": worker,
        "hitl_resume": run.resume_decision is not None,
    }
    token_falla = fault_var.set(run.fault)
    try:
        with (
            run_context(run.thread_id, metadata),
            tracer().start_as_current_span(
                "run.execute", attributes=run_attributes(run.thread_id, run.run_id, metadata)
            ) as span,
        ):
            await rt.store.update(run.run_id, trace_id=current_trace_id())
            try:
                async with asyncio.timeout(s.run_timeout_s):  # LLM colgado, red lenta...
                    modo, entrada = await prepare_input(rt.graph, config, run)
                    span.set_attribute("run.mode", modo)
                    if modo == "resume" and run.resume_decision is not None:
                        d = run.resume_decision
                        span.add_event("hitl.resume", {"approved": d.approved, "approver": d.approver})
                    await rt.bus.publish(RunStarted(run_id=run.run_id, thread_id=run.thread_id, resumed=modo != "new"))
                    if modo != "none":
                        async for modo_stream, chunk in rt.graph.astream(entrada, config, stream_mode=STREAM_MODES):
                            await _publicar_chunk(rt, run, modo_stream, chunk, span)
                    snapshot = await rt.graph.aget_state(config)
            except RunCancelled:
                span.add_event("run.cancelled")
                span.set_attribute("run.status", RunStatus.CANCELLED.value)
                logger.info("Run %s cancelado durante la ejecución", run.run_id)
                await _guardar_uso(rt, run, uso)
                return
            except Exception as exc:
                mark_error(span, exc)
                span.set_attribute("run.status", RunStatus.FAILED.value)
                await fail_run(rt, run, exc, add_usage(run.usage, uso.usage_metadata, s))
                return
            await _finalizar(rt, run, snapshot, uso, span)
    finally:
        fault_var.reset(token_falla)


async def _guardar_uso(rt: Runtime, run: RunRecord, uso: UsageTracker) -> None:
    usage = add_usage(run.usage, uso.usage_metadata, rt.settings)
    usage.llm_calls = run.usage.llm_calls + uso.calls
    await rt.store.update(run.run_id, usage=usage)


async def _finalizar(rt: Runtime, run: RunRecord, snapshot: Any, uso: UsageTracker, span: Any) -> None:
    valores = snapshot.values or {}
    usage = add_usage(run.usage, uso.usage_metadata, rt.settings)
    usage.llm_calls = run.usage.llm_calls + uso.calls
    costo = valores.get("cost_estimate")
    estimado = costo.costo_usd if costo else None
    span.set_attribute("run.cost_usd", usage.cost_usd)
    try:
        if snapshot.interrupts:
            pausa = snapshot.interrupts[0]
            payload = {**pausa.value, "interrupt_id": pausa.id}
            fase = payload.get("fase", "")
            span.add_event("hitl.pause", {"phase": fase, "reason": payload.get("motivo", "")})
            span.set_attribute("run.status", RunStatus.AWAITING_APPROVAL.value)
            span.set_attribute("run.hitl", True)
            await rt.store.transition(
                run.run_id,
                RunStatus.AWAITING_APPROVAL,
                expect={RunStatus.RUNNING},
                pending_action=payload,
                resume_decision=None,
                usage=usage,
                estimated_cost_usd=estimado,
                # En la pausa de ACCIÓN el análisis ya terminó: quien aprueba registrar la
                # oportunidad tiene que ver el dictamen. En la de presupuesto todavía no corrió
                # nada (y el estado aún tiene los artefactos del turno anterior): no se muestra.
                **(
                    {"final_answer": valores.get("final_answer"), "result": summarize_result(valores)}
                    if fase == "accion"
                    else {}
                ),
            )
            await rt.bus.publish(
                HitlRequired(
                    run_id=run.run_id,
                    action="registrar_oportunidad" if fase == "accion" else "aprobar_presupuesto",
                    reason=payload.get("motivo", ""),
                    estimated_cost_usd=payload.get("costo_estimado_usd"),
                    payload=payload,
                )
            )
            logger.info("Run %s en espera de aprobación (%s)", run.run_id, payload.get("motivo"))
            return
        if snapshot.next:  # no debería pasar: el grafo se detuvo sin pausa ni final
            exc = RuntimeError(f"El grafo se detuvo antes de terminar (siguiente: {snapshot.next}).")
            mark_error(span, exc)
            await fail_run(rt, run, exc, usage)
            return
        estado = RunStatus.REJECTED if valores.get("rejected") else RunStatus.DONE
        span.set_attribute("run.status", estado.value)
        final = await rt.store.transition(
            run.run_id,
            estado,
            expect={RunStatus.RUNNING},
            final_answer=valores.get("final_answer"),
            result=summarize_result(valores),
            usage=usage,
            estimated_cost_usd=estimado,
            pending_action=None,
            resume_decision=None,
        )
        await rt.bus.publish(
            RunCompleted(run_id=run.run_id, status=estado, final_answer=final.final_answer, usage=usage)
        )
        logger.info("Run %s terminó: %s (USD %.4f)", run.run_id, estado.value, usage.cost_usd)
    except InvalidTransitionError:
        # Lo cancelaron justo al terminar: gana la cancelación (ya publicó su evento).
        if await rt.store.get_status(run.run_id) is not RunStatus.CANCELLED:
            raise
        logger.info("Run %s cancelado antes de guardar el resultado", run.run_id)


async def fail_run(rt: Runtime, run: RunRecord, exc: BaseException, usage: Usage | None = None) -> None:
    """FAILED + run.failed. Si el run ya estaba en un estado final (cancelado), no se toca."""
    error = error_info(exc)
    logger.warning("Run %s FAILED (%s): %s", run.run_id, error.type, error.message)
    logger.debug("Detalle del error del run %s", run.run_id, exc_info=exc)
    campos: dict[str, Any] = {"error": error, "pending_action": None, "resume_decision": None}
    if usage is not None:
        campos["usage"] = usage
    try:
        await rt.store.transition(run.run_id, RunStatus.FAILED, **campos)
    except InvalidTransitionError:
        return
    await rt.bus.publish(RunFailed(run_id=run.run_id, error=error))


async def process_run(run_id: str, rt: Runtime, worker: str) -> None:
    """Toma el lease, marca RUNNING y ejecuta un tramo. Nunca lanza (salvo CancelledError,
    que se propaga para el apagado ordenado)."""
    store = rt.store
    # El lease dura más que el timeout del run: si el worker muere, vence solo.
    if not await store.acquire_lease(run_id, worker, int(rt.settings.run_timeout_s) + 60):
        logger.info("[%s] el run %s ya lo procesa otro worker", worker, run_id)
        return
    run: RunRecord | None = None
    try:
        run = await store.find_run(run_id)
        if run is None or run.status in TERMINAL_STATUSES or run.status is RunStatus.AWAITING_APPROVAL:
            return  # venció, ya terminó o espera una decisión: nada que hacer
        with log_context(run_id=run.run_id, thread_id=run.thread_id, request_id=run.request_id):
            if rt.llm_error is not None:  # falta la key: falla claro, sin tocar el grafo
                await fail_run(rt, run, rt.llm_error)
                return
            run = await store.transition(
                run_id, RunStatus.RUNNING, expect={RunStatus.PENDING, RunStatus.RUNNING}, attempts=run.attempts + 1
            )
            logger.info("[%s] run %s RUNNING (intento %d)", worker, run_id, run.attempts)
            await execute_segment(run, rt, worker)
    except asyncio.CancelledError:
        # Apagado: el run queda RUNNING y la recuperación del próximo arranque lo retoma.
        logger.warning("[%s] run %s interrumpido por apagado; se retomará al reiniciar", worker, run_id)
        raise
    except Exception as exc:  # red de seguridad: incluso un fallo de Redis termina en FAILED
        logger.exception("[%s] error no controlado en el run %s", worker, run_id)
        if run is not None:
            try:
                await fail_run(rt, run, exc)
            except Exception:  # si Redis está caído no hay dónde escribir
                logger.error("No se pudo marcar FAILED el run %s (¿Redis caído?)", run_id)
    finally:
        try:
            await store.release_lease(run_id, worker)
        except Exception:
            logger.debug("No se pudo liberar el lease de %s", run_id, exc_info=True)


@traced("worker.recover_runs")
async def recover_runs(rt: Runtime) -> list[str]:
    """Al arrancar: reencola lo que un reinicio dejó colgado.

    - RUNNING sin lease vigente: el proceso murió en el medio -> PENDING + cola.
    - PENDING fuera de la cola: se cayó la API entre aprobar y encolar -> cola.
    Si otro proceso vivo tiene el lease, no se toca.
    """
    store = rt.store
    reencolados: list[str] = []
    for run_id in await store.ids_in_status(RunStatus.RUNNING):
        if await store.has_lease(run_id):
            continue
        try:
            await store.transition(run_id, RunStatus.PENDING, expect={RunStatus.RUNNING})
        except Exception as exc:  # venció o lo tomó otro proceso entre la lectura y la escritura
            logger.info("Recuperación: el run %s no se reencola (%s)", run_id, type(exc).__name__)
            continue
        await store.enqueue(run_id)
        reencolados.append(run_id)
    en_cola = set(await rt.redis.lrange("runs:queue", 0, -1))
    for run_id in await store.ids_in_status(RunStatus.PENDING):
        if run_id not in en_cola and run_id not in reencolados and not await store.has_lease(run_id):
            await store.enqueue(run_id)
            reencolados.append(run_id)
    if reencolados:
        logger.warning("Recuperación: %d run(s) reencolados: %s", len(reencolados), reencolados)
    return reencolados


# ---------------------------------------------------------------------------
# Pool de workers asyncio
# ---------------------------------------------------------------------------
class WorkerPool:
    def __init__(self, rt: Runtime, size: int, prefix: str = "worker") -> None:
        self.rt = rt
        self.size = size
        self.prefix = prefix
        self._stop = asyncio.Event()
        self._tasks: list[asyncio.Task[None]] = []

    @property
    def alive(self) -> int:
        return sum(1 for t in self._tasks if not t.done())

    def start(self) -> None:
        self._tasks = [
            asyncio.create_task(self._loop(f"{self.prefix}-{i}"), name=f"{self.prefix}-{i}")
            for i in range(1, self.size + 1)
        ]
        logger.info("%d worker(s) iniciados", self.size)

    async def stop(self, grace_s: float = 10.0) -> None:
        """Apagado ordenado: dejan de tomar runs y se espera a los que están trabajando. Lo que
        no termine en `grace_s` se cancela y se retoma desde su checkpoint al reiniciar."""
        self._stop.set()
        if not self._tasks:
            return
        _, pendientes = await asyncio.wait(self._tasks, timeout=grace_s)
        for tarea in pendientes:
            tarea.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        logger.info("Workers detenidos")

    async def _loop(self, name: str) -> None:
        espera = 1.0
        while not self._stop.is_set():
            try:
                run_id = await self.rt.store.dequeue()  # espera <= 2 s y vuelve a mirar _stop
                espera = 1.0
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # Redis caído: reintento con backoff, sin morir
                logger.warning(
                    "[%s] no se pudo leer la cola (%s); reintento en %.0f s", name, type(exc).__name__, espera
                )
                await asyncio.sleep(espera)
                espera = min(espera * 2, 30)
                continue
            if run_id:
                await process_run(run_id, self.rt, name)
