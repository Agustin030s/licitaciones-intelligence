"""Grafo de agentes: supervisor + especialistas + validación + HITL, con checkpointer.

    START -> prepare_run ─┬─(costo > umbral)─> human_approval ─┬─(aprobó)──> supervisor
                          └──────────────────> supervisor       └─(rechazó)─> END
    supervisor <-> research / requirements / eligibility / synthesizer / validation
    supervisor ─(finish)─> propose_action ─┬─(hay acción)─> human_approval ─┬─(aprobó)──> execute_action -> END
                                           └─> END                          └─(rechazó)─> END

Todo se inyecta (checkpointer y GraphDeps): en los tests van LLMs simulados,
herramientas sobre un corpus en memoria, fakeredis y MemorySaver. Las funciones
de ruteo devuelven un Literal y cada add_conditional_edges lleva su path_map
explícito: el diagrama exportado muestra solo aristas reales.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Literal, cast

from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from backend.core.config import Settings
from backend.core.llm import LLMBundle
from backend.domain.company import PerfilEmpresa
from backend.rag.models import PliegoMetadata
from backend.tools.crm_tools import CrmOutbox
from backend.tools.search_tools import SearchToolkit

from .eligibility_agent import crear_nodo_eligibility
from .hitl import (
    crear_nodo_execute_action,
    crear_nodo_human_approval,
    crear_nodo_prepare_run,
    crear_nodo_propose_action,
    fase_actual,
    requiere_aprobacion,
    ultima_aprobacion,
)
from .requirements_agent import crear_nodo_requirements
from .research_agent import crear_nodo_research
from .state import IntelligenceState
from .supervisor import crear_nodo_supervisor
from .synthesizer_agent import crear_nodo_synthesizer
from .validation import crear_nodo_validation


def _sin_perfil() -> PerfilEmpresa:
    raise RuntimeError("GraphDeps sin perfil de empresa: inyectar `perfil`.")


@dataclass
class GraphDeps:
    """Dependencias del grafo (inyección explícita: nada se crea dentro de los nodos)."""

    settings: Settings
    llms: LLMBundle
    search: SearchToolkit | None = None
    perfil: Callable[[], PerfilEmpresa] = _sin_perfil
    pliegos: Mapping[str, PliegoMetadata] = field(default_factory=dict)
    crm: CrmOutbox | None = None
    hoy: Callable[[], date] = date.today

    @classmethod
    def para_diagrama(cls, settings: Settings) -> GraphDeps:
        """Sin modelos ni servicios: alcanza para compilar y dibujar el grafo sin API keys."""
        return cls(settings=settings, llms=LLMBundle.empty())


# ---------------------------------------------------------------------------
# Ruteo (determinista: las reglas viven en el código)
# ---------------------------------------------------------------------------
RutaPreparacion = Literal["human_approval", "supervisor"]
RutaSupervisor = Literal["research", "requirements", "eligibility", "synthesizer", "validation", "propose_action"]
RutaAccion = Literal["human_approval", "__end__"]
RutaAprobacion = Literal["supervisor", "execute_action", "__end__"]
# END vale "__end__" pero está tipado como str: para que las rutas sean Literal se usa el valor.
FIN: Literal["__end__"] = "__end__"  # test_graph verifica que coincide con END


def ruta_tras_preparar(state: Mapping[str, Any]) -> RutaPreparacion:
    return "human_approval" if requiere_aprobacion(state)[0] else "supervisor"


def ruta_desde_supervisor(state: Mapping[str, Any]) -> RutaSupervisor:
    """ "finish" NO es END: siempre pasa por propose_action. El supervisor no tiene
    forma de saltearse el control de acciones con efectos secundarios."""
    destino = state.get("next_agent")
    if destino in ("research", "requirements", "eligibility", "synthesizer", "validation"):
        return cast(RutaSupervisor, destino)
    return "propose_action"


def ruta_tras_proponer(state: Mapping[str, Any]) -> RutaAccion:
    return "human_approval" if requiere_aprobacion(state)[0] else FIN


def ruta_tras_aprobacion(state: Mapping[str, Any]) -> RutaAprobacion:
    fase = fase_actual(state)
    decision = ultima_aprobacion(state, fase)  # la decisión de ESTA fase y de este turno
    if decision is None:  # no era crítica: flujo normal
        return "supervisor" if fase == "presupuesto" else FIN
    if not decision.approved:
        return FIN
    return "supervisor" if fase == "presupuesto" else "execute_action"


# ---------------------------------------------------------------------------
# Construcción
# ---------------------------------------------------------------------------
def build_graph(checkpointer: Any, deps: GraphDeps) -> CompiledStateGraph[Any, Any, Any, Any]:
    s, llms = deps.settings, deps.llms
    g = StateGraph(IntelligenceState)
    g.add_node("prepare_run", crear_nodo_prepare_run(s))
    g.add_node("human_approval", crear_nodo_human_approval())
    g.add_node("supervisor", crear_nodo_supervisor(llms.supervisor, s, deps.pliegos))
    g.add_node("research", crear_nodo_research(llms.researcher, deps.search, s))
    g.add_node("requirements", crear_nodo_requirements(llms.requirements, deps.search, deps.pliegos, s))
    g.add_node("eligibility", crear_nodo_eligibility(llms.eligibility, deps.perfil, deps.hoy, s))
    g.add_node("synthesizer", crear_nodo_synthesizer(llms.synthesizer))
    g.add_node("validation", crear_nodo_validation(llms.judge, s, deps.pliegos))
    g.add_node("propose_action", crear_nodo_propose_action())
    g.add_node("execute_action", crear_nodo_execute_action(deps.crm))

    g.add_edge(START, "prepare_run")
    g.add_conditional_edges(
        "prepare_run", ruta_tras_preparar, {"human_approval": "human_approval", "supervisor": "supervisor"}
    )
    g.add_conditional_edges(
        "supervisor",
        ruta_desde_supervisor,
        {
            "research": "research",
            "requirements": "requirements",
            "eligibility": "eligibility",
            "synthesizer": "synthesizer",
            "validation": "validation",
            "propose_action": "propose_action",
        },
    )
    for nodo in ("research", "requirements", "eligibility", "synthesizer", "validation"):
        g.add_edge(nodo, "supervisor")
    g.add_conditional_edges("propose_action", ruta_tras_proponer, {"human_approval": "human_approval", END: END})
    g.add_conditional_edges(
        "human_approval",
        ruta_tras_aprobacion,
        {"supervisor": "supervisor", "execute_action": "execute_action", END: END},
    )
    g.add_edge("execute_action", END)
    return g.compile(checkpointer=checkpointer)


def run_config(thread_id: str, settings: Settings) -> dict[str, Any]:
    """Config de una ejecución: el thread_id identifica el checkpoint y el recursion_limit
    es la última red de seguridad (MAX_STEPS y MAX_REVISIONS cortan mucho antes)."""
    return {"configurable": {"thread_id": thread_id}, "recursion_limit": settings.recursion_limit}


def export_mermaid(path: Path, settings: Settings) -> str:
    """Dibuja el grafo en Mermaid (sin API keys) y lo guarda en `path`."""
    diagrama = build_graph(None, GraphDeps.para_diagrama(settings)).get_graph().draw_mermaid()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(diagrama, encoding="utf-8")
    return diagrama
