"""Human-in-the-loop: costo estimado, propuesta de acción y aprobación humana.

Dos puntos de control, resueltos por el MISMO nodo human_approval:

    START -> prepare_run -> [costo > umbral] -> human_approval (fase "presupuesto")
                         -> supervisor -> ... -> finish
    finish -> propose_action -> [hay acción] -> human_approval (fase "accion")
                                                -> execute_action (solo si se aprobó)

Reglas (en CÓDIGO, no en el prompt):
1. Registrar una oportunidad en el CRM tiene efectos secundarios: SIEMPRE pide
   aprobación. El supervisor no puede saltársela: "finish" siempre pasa por
   propose_action, y execute_action solo es alcanzable desde human_approval.
2. Si el costo ESTIMADO del run supera HITL_COST_THRESHOLD_USD, se pide
   aprobación ANTES de ejecutar a los especialistas (aprobar un gasto después
   de hacerlo no sirve).

Por qué hace falta el checkpointer: interrupt() corta la ejecución y la pausa
puede durar horas. El estado queda guardado (Redis en producción) bajo el
thread_id; cuando llega la decisión, cualquier worker lo retoma con
Command(resume=decisión) desde ese mismo punto, aunque la API se haya reiniciado.
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Mapping
from typing import Any, Literal

from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langgraph.types import interrupt

from backend.core.config import LLMRole, Settings
from backend.core.errors import StorageError
from backend.core.llm import estimate_cost_usd
from backend.domain.licitacion import Recomendacion
from backend.domain.runs import ApprovalDecision
from backend.tools.crm_tools import CrmOutbox, ResultadoRegistro

from .base import Nodo
from .state import (
    ApprovalRecord,
    Contribution,
    CostEstimate,
    FaseAprobacion,
    PendingAction,
    informe_vigente,
    licitacion_objetivo,
    turno,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Estimación de costo ANTES de ejecutar (regla 2)
# ---------------------------------------------------------------------------
# Tokens (entrada, salida) por rol para un turno completo. Son ESTIMACIONES de
# diseño (supervisor: ~2.500 tokens por decisión; especialistas: bucle ReAct +
# extracción); se recalibran con las corridas reales de la fase 5 (Phoenix).
PERFILES_TOKENS: dict[str, dict[LLMRole, tuple[int, int]]] = {
    # Pregunta puntual: research -> synthesizer (2 decisiones del supervisor con LLM).
    "consulta": {
        "supervisor": (5_000, 500),
        "synthesizer": (6_000, 1_000),
        "specialist": (25_000, 2_500),
        "judge": (6_000, 400),
    },
    # Análisis de elegibilidad: requirements -> eligibility -> synthesizer (4 decisiones).
    "analisis": {
        "supervisor": (10_000, 1_000),
        "synthesizer": (10_000, 1_500),
        "specialist": (90_000, 8_000),
        "judge": (10_000, 500),
    },
}
# Pide un análisis si la consulta busca una DECISIÓN o los requisitos de un pliego. Términos
# como "garantía" no alcanzan: "¿qué garantía fija la normativa?" es una consulta puntual.
RE_ANALISIS = re.compile(r"elegib|presentar|conviene|podemos|requisitos|analiz|oportunidad|puntaje|recomend", re.I)


def estimar_costo(task: str, settings: Settings) -> CostEstimate:
    """Heurística simple y auditable: el perfil depende de si la consulta pide un análisis.

    El resultado es un ORDEN DE MAGNITUD para decidir si pedir aprobación; el
    costo real queda después en el registro del run y en Phoenix.
    """
    perfil: Literal["consulta", "analisis"] = "analisis" if RE_ANALISIS.search(task) else "consulta"
    tokens: dict[str, tuple[int, int]] = {}
    for rol, (entrada, salida) in PERFILES_TOKENS[perfil].items():
        modelo = settings.model_for(rol)
        previa = tokens.get(modelo, (0, 0))
        tokens[modelo] = (previa[0] + entrada, previa[1] + salida)
    costos = {m: estimate_cost_usd(m, e, s, settings) for m, (e, s) in tokens.items()}
    sin_precio = sorted(m for m, c in costos.items() if c is None)
    total = None if sin_precio else round(sum(c for c in costos.values() if c is not None), 4)
    return CostEstimate(
        perfil=perfil,
        costo_usd=total,
        umbral_usd=settings.hitl_cost_threshold_usd,
        tokens=tokens,
        modelos_sin_precio=sin_precio,
    )


# ---------------------------------------------------------------------------
# Reglas de aprobación
# ---------------------------------------------------------------------------
def fase_actual(state: Mapping[str, Any]) -> FaseAprobacion:
    """Con una acción propuesta en este turno, la fase es "accion"; si no, "presupuesto"."""
    return "accion" if state.get("pending_action") else "presupuesto"


def ultima_aprobacion(state: Mapping[str, Any], fase: FaseAprobacion) -> ApprovalRecord | None:
    t = turno(state)
    return next((a for a in reversed(state.get("approvals") or []) if a.turn == t and a.fase == fase), None)


def requiere_aprobacion(state: Mapping[str, Any]) -> tuple[bool, str]:
    """¿Hay que pausar AHORA para pedir aprobación? (crítica, motivo). Sin LLM: la
    decisión de pausar no puede depender de que un modelo "se acuerde" de pedir permiso."""
    fase = fase_actual(state)
    if ultima_aprobacion(state, fase) is not None:  # cada fase se decide una sola vez por turno
        return False, ""
    if fase == "accion":
        accion: PendingAction = state["pending_action"]
        return True, f"Acción con efectos secundarios: {accion.tipo} para {accion.licitacion_id}."
    costo: CostEstimate | None = state.get("cost_estimate")
    if costo is not None:
        if costo.costo_usd is None:
            return (
                True,
                f"No hay precio cargado para {', '.join(costo.modelos_sin_precio)}: no se puede estimar el costo.",
            )
        if costo.costo_usd > costo.umbral_usd:
            return True, f"Costo estimado USD {costo.costo_usd:.4f} > umbral USD {costo.umbral_usd}."
    return False, ""


def proponer_accion(state: Mapping[str, Any]) -> tuple[PendingAction | None, str]:
    """Propone registrar la oportunidad a partir del INFORME (nunca del texto libre del LLM).

    Se propone si hay un informe de elegibilidad de este análisis que no recomienda
    NO_PRESENTARSE, y no se decidió ya (aprobado o rechazado) en este thread para la
    misma licitación y recomendación: no se le vuelve a preguntar lo mismo al humano.
    """
    if state.get("out_of_scope") or state.get("rejected"):
        return None, "no corresponde proponer acciones"
    lid = licitacion_objetivo(state)
    informe = informe_vigente(state, lid)
    if lid is None or informe is None:
        return None, "no hay informe de elegibilidad"
    if informe.recomendacion is Recomendacion.NO_PRESENTARSE:
        return None, f"{lid}: la recomendación es NO_PRESENTARSE"
    previas = [
        a
        for a in state.get("approvals") or []
        if a.fase == "accion" and a.licitacion_id == lid and a.recomendacion == informe.recomendacion.value
    ]
    if previas:
        return None, f"{lid}: la oportunidad ya se {'aprobó' if previas[-1].approved else 'rechazó'} en este thread"
    accion = PendingAction(
        licitacion_id=lid,
        recomendacion=informe.recomendacion.value,
        puntaje=informe.puntaje,
        motivo=f"Registrar {lid} como oportunidad ({informe.recomendacion.value}, puntaje {informe.puntaje}/100).",
    )
    return accion, accion.motivo


def payload_aprobacion(state: Mapping[str, Any], motivo: str) -> dict[str, Any]:
    """Lo que ve el humano: qué se propone, por qué, cuánto cuesta y un resumen."""
    respuesta = state.get("final_answer") or ""
    costo: CostEstimate | None = state.get("cost_estimate")
    accion: PendingAction | None = state.get("pending_action")
    return {
        "fase": fase_actual(state),
        "motivo": motivo,
        "accion": accion.model_dump(mode="json") if accion else None,
        "costo_estimado_usd": costo.costo_usd if costo else None,
        "umbral_usd": costo.umbral_usd if costo else None,
        "resumen": (respuesta[:1200] + ("..." if len(respuesta) > 1200 else ""))
        if respuesta
        else f"Todavía no se ejecutó ningún agente. Consulta: {state.get('task')}",
        "respuesta_esperada": {
            "approved": "bool",
            "approver": "str",
            "comment": "str | None",
            "responsable": "str | None (solo para registrar la oportunidad)",
        },
    }


# ---------------------------------------------------------------------------
# Nodos
# ---------------------------------------------------------------------------
ASSISTANT_NAME = "assistant"


def respuesta_final(texto: str) -> AIMessage:
    """La respuesta que ve el usuario. Los demás AIMessage del estado son notas internas
    de cada agente ([research] ..., [supervisor] ...), no parte del chat."""
    return AIMessage(content=texto, name=ASSISTANT_NAME)


def crear_nodo_prepare_run(settings: Settings) -> Nodo:
    async def prepare_run(state: dict[str, Any]) -> dict[str, Any]:
        """Abre un turno nuevo: reinicia el control del flujo y estima el costo."""
        t = turno(state) + 1
        estimacion = estimar_costo(state.get("task") or "", settings)
        return {
            "turn": t,
            "step_count": 0,
            "revision_counts": None,
            "next_agent": None,
            "current_instruction": "",
            "validation": None,
            "final_answer": None,
            "out_of_scope": False,
            "pending_action": None,
            "executed_action": None,
            "rejected": False,
            "cost_estimate": estimacion,
            "contributions": [
                Contribution(
                    agent="cost_control",
                    turn=t,
                    step=0,
                    summary=f"Costo estimado antes de ejecutar: USD {estimacion.costo_usd} "
                    f"(perfil {estimacion.perfil}, "
                    f"umbral USD {estimacion.umbral_usd}).",
                    data=estimacion.model_dump(mode="json"),
                )
            ],
        }

    return prepare_run


def crear_nodo_propose_action() -> Nodo:
    async def propose_action(state: dict[str, Any]) -> dict[str, Any]:
        accion, explicacion = proponer_accion(state)
        salida: dict[str, Any] = {
            "pending_action": accion,
            "contributions": [
                Contribution(
                    agent="hitl",
                    turn=turno(state),
                    step=state.get("step_count", 0),
                    summary=f"Acción: {explicacion}",
                    data={"pending_action": accion.model_dump(mode="json") if accion else None},
                )
            ],
        }
        # Cierre del turno: la respuesta definitiva queda en el historial del checkpoint como
        # mensaje "assistant" (GET /threads/{id} lo lee de acá, también tras un reinicio).
        if state.get("final_answer"):
            salida["messages"] = [respuesta_final(state["final_answer"])]
        return salida

    return propose_action


def crear_nodo_human_approval() -> Nodo:
    async def human_approval(state: dict[str, Any]) -> dict[str, Any]:
        critica, motivo = requiere_aprobacion(state)
        if not critica:
            return {}
        # interrupt() detiene el grafo ACÁ y guarda el checkpoint. Al reanudar con
        # Command(resume=decisión) el nodo se re-ejecuta DESDE EL PRINCIPIO y esta
        # llamada devuelve la decisión: por eso todo lo anterior es determinista y
        # sin efectos secundarios. (El evento hitl.required lo arma el worker a
        # partir del interrupt, no este nodo: si lo emitiera acá, se duplicaría al reanudar.)
        crudo = interrupt(payload_aprobacion(state, motivo))
        decision = ApprovalDecision.model_validate(crudo)
        fase = fase_actual(state)
        accion: PendingAction | None = state.get("pending_action")
        registro = ApprovalRecord(
            turn=turno(state),
            fase=fase,
            approved=decision.approved,
            approver=decision.approver,
            responsable=decision.responsable or decision.approver,
            comment=decision.comment,
            decided_at=decision.decided_at,
            motivo=motivo,
            licitacion_id=accion.licitacion_id if accion else None,
            recomendacion=accion.recomendacion if accion else None,
        )
        veredicto = "APROBADA" if decision.approved else "RECHAZADA"
        salida: dict[str, Any] = {
            "approvals": [registro],
            "contributions": [
                Contribution(
                    agent="hitl",
                    turn=registro.turn,
                    step=state.get("step_count", 0),
                    summary=f"Aprobación ({fase}) {veredicto} por {decision.approver}: "
                    f"{decision.comment or 'sin comentario'}",
                    data=registro.model_dump(mode="json"),
                )
            ],
            "messages": [AIMessage(content=f"[hitl] {fase} {veredicto}", name="hitl")],
        }
        if not decision.approved:
            salida["rejected"] = True
            if fase == "presupuesto":
                costo = state.get("cost_estimate")
                salida["final_answer"] = (
                    f"Ejecución cancelada: no se aprobó el costo estimado (USD {costo.costo_usd if costo else '?'})."
                )
                salida["messages"] = [*salida["messages"], respuesta_final(salida["final_answer"])]
        return salida

    return human_approval


def crear_nodo_execute_action(crm: CrmOutbox | None) -> Nodo:
    async def execute_action(state: dict[str, Any], config: RunnableConfig) -> dict[str, Any]:
        accion: PendingAction | None = state.get("pending_action")
        aprobacion = ultima_aprobacion(state, "accion")
        # Defensa en profundidad: aunque el ruteo ya lo garantiza, sin aprobación no se ejecuta.
        if accion is None or aprobacion is None or not aprobacion.approved:
            raise RuntimeError("execute_action sin una aprobación humana vigente.")
        if crm is None:
            raise RuntimeError("execute_action necesita el outbox del CRM (CrmOutbox).")
        thread_id = (config.get("configurable") or {}).get("thread_id")
        mensaje = await crm.tool().ainvoke(
            {
                "type": "tool_call",
                "id": f"call_{uuid.uuid4().hex[:8]}",
                "name": "registrar_oportunidad",
                "args": {
                    "licitacion_id": accion.licitacion_id,
                    "recomendacion": accion.recomendacion,
                    "responsable": aprobacion.responsable or aprobacion.approver,
                    "puntaje": accion.puntaje,
                    "comentario": aprobacion.comment,
                    "clave_idempotencia": f"{thread_id}:{accion.licitacion_id}" if thread_id else None,
                },
            }
        )
        resultado = mensaje.artifact if isinstance(mensaje, ToolMessage) else None
        if not isinstance(resultado, ResultadoRegistro) or not resultado.ok or resultado.oportunidad is None:
            error = resultado.error if isinstance(resultado, ResultadoRegistro) else "respuesta inesperada"
            raise StorageError(f"No se pudo registrar la oportunidad: {error}")
        opp = resultado.oportunidad
        logger.info(
            "Oportunidad %s registrada para %s (duplicada=%s)", opp.oportunidad_id, opp.licitacion_id, opp.duplicada
        )
        return {
            "executed_action": opp,
            "contributions": [
                Contribution(
                    agent="hitl",
                    turn=turno(state),
                    step=state.get("step_count", 0),
                    summary=f"Oportunidad {opp.oportunidad_id} registrada en el CRM (responsable {opp.responsable}).",
                    data=opp.model_dump(mode="json"),
                )
            ],
        }

    return execute_action
