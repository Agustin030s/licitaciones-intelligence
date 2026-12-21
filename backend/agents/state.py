"""Estado compartido del grafo: el ÚNICO canal de comunicación entre agentes.

Ningún agente llama a otro. Cada nodo lee el estado, hace su parte y devuelve
SOLO las claves que le corresponden; LangGraph las combina con el reducer de
cada campo.

Reducers:
- `operator.add` en los artefactos (contributions, findings, requirements,
  eligibility, calculations, sources, approvals): registro de SOLO AGREGADO.
  Un nodo devuelve lo nuevo; nadie puede borrar ni reescribir lo que aportó
  otro agente, y la historia completa queda para auditar.
- `merge_counts` en revision_counts: suma por agente (None lo reinicia).
- Último valor gana: campos con UN solo dueño (next_agent lo escribe el
  supervisor, final_answer el sintetizador, validation el validador...).

Turnos: un thread es una conversación y cada pregunta es un "turno". Los
artefactos de turnos anteriores se conservan (si ya se extrajeron los
requisitos de un pliego, la repregunta no los vuelve a extraer), pero el
control del flujo (pasos, revisiones, contribuciones que cuentan para el
supervisor) se mira SOLO en el turno actual.
"""

from __future__ import annotations

import json
import operator
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, date, datetime
from typing import Annotated, Any, Literal

from langchain_core.messages import HumanMessage
from langgraph.graph import MessagesState
from pydantic import BaseModel, Field

from backend.domain.licitacion import Calculo, InformeElegibilidad, RequisitosLicitacion
from backend.tools.crm_tools import Oportunidad

AgentName = Literal["research", "requirements", "eligibility", "synthesizer"]
NextAgent = Literal["research", "requirements", "eligibility", "synthesizer", "validation", "finish"]
SPECIALISTS: tuple[AgentName, ...] = ("research", "requirements", "eligibility", "synthesizer")
FaseAprobacion = Literal["presupuesto", "accion"]


def _ahora() -> datetime:
    return datetime.now(UTC)


# ---------------------------------------------------------------------------
# Artefactos
# ---------------------------------------------------------------------------
class Contribution(BaseModel):
    """QUIÉN aportó QUÉ, en qué turno y paso. Es la base de la trazabilidad (y de los conflictos)."""

    agent: str
    turn: int
    step: int
    summary: str
    data: dict[str, Any] = Field(default_factory=dict)
    sources: list[str] = Field(default_factory=list, description="Citas [doc_id p.N] que respaldan el aporte.")
    timestamp: datetime = Field(default_factory=_ahora)


class Finding(BaseModel):
    """Un hallazgo del investigador: afirmación + cita TEXTUAL + documento y página."""

    claim: str
    quote: str
    doc_id: str
    page: int
    doc_type: str | None = None
    turn: int = 0

    @property
    def etiqueta(self) -> str:
        return f"[{self.doc_id} p.{self.page}]"


class SourceRef(BaseModel):
    """Una página que una herramienta DEVOLVIÓ en este thread. El validador solo
    acepta citas a páginas de esta lista: una cita a una página que nadie leyó es inventada."""

    doc_id: str
    page: int
    doc_type: str | None = None
    turn: int = 0

    @property
    def etiqueta(self) -> str:
        return f"[{self.doc_id} p.{self.page}]"


class ValidationReport(BaseModel):
    passed: bool
    turn: int
    scores: dict[str, int] = Field(default_factory=dict)
    issues: list[str] = Field(default_factory=list)
    agent_to_refine: AgentName | None = None
    feedback: str = ""
    # Huella de la respuesta evaluada: si el sintetizador escribe otra, este
    # reporte ya no aplica (evita dar por aprobada una respuesta que nadie validó).
    answer_id: str = ""


class SupervisorDecision(BaseModel):
    """Salida estructurada del supervisor."""

    next_agent: NextAgent
    instruction: str = Field(description="Instrucción ESPECÍFICA y accionable para el agente elegido.")
    reasoning: str = Field(description="Por qué se elige ese agente (1 o 2 oraciones).")
    fuera_de_alcance: bool = Field(
        default=False,
        description="True solo si la consulta no trata sobre licitaciones públicas, la normativa de compras "
        "o el perfil de la empresa.",
    )


class CostEstimate(BaseModel):
    perfil: Literal["consulta", "analisis"]
    costo_usd: float | None
    umbral_usd: float
    tokens: dict[str, tuple[int, int]] = Field(default_factory=dict, description="modelo -> (entrada, salida)")
    modelos_sin_precio: list[str] = Field(default_factory=list)


class PendingAction(BaseModel):
    tipo: Literal["registrar_oportunidad"] = "registrar_oportunidad"
    licitacion_id: str
    recomendacion: str
    puntaje: int | None = None
    motivo: str


class ApprovalRecord(BaseModel):
    turn: int
    fase: FaseAprobacion
    approved: bool
    licitacion_id: str | None = None
    recomendacion: str | None = None
    approver: str
    responsable: str | None = None
    comment: str | None = None
    decided_at: datetime = Field(default_factory=_ahora)
    motivo: str = ""


# Artefactos Pydantic que viajan en el estado. El checkpointer de Redis
# (serializador JSON) SOLO reconstruye las clases de esta lista; cualquier otra
# volvería como dict y el código fallaría al reanudar un run (lección del M7).
# test_checkpointer verifica que la lista cubra todo lo alcanzable desde el estado.
STATE_MODELS: tuple[type[BaseModel], ...] = (
    Contribution,
    Finding,
    SourceRef,
    ValidationReport,
    SupervisorDecision,
    CostEstimate,
    PendingAction,
    ApprovalRecord,
    Oportunidad,
    Calculo,
    InformeElegibilidad,
    RequisitosLicitacion,
)


# ---------------------------------------------------------------------------
# Reducers
# ---------------------------------------------------------------------------
def merge_counts(actual: dict[str, int] | None, nuevo: dict[str, int] | None) -> dict[str, int]:
    """Suma contadores por clave ({'research': 1} + {'research': 1} = {'research': 2}).

    Un nodo devuelve solo el INCREMENTO, sin leer ni pisar los de otros agentes.
    `None` reinicia (lo usa prepare_run al empezar un turno nuevo).
    """
    if nuevo is None:
        return {}
    resultado = dict(actual or {})
    for agente, n in nuevo.items():
        resultado[agente] = resultado.get(agente, 0) + n
    return resultado


class IntelligenceState(MessagesState):
    """Estado del grafo. `messages` (heredado) usa el reducer add_messages."""

    # Entrada del turno
    task: str
    licitacion_id: str | None
    # Fecha de referencia del análisis (ISO "AAAA-MM-DD"; None = hoy). Permite analizar un proceso
    # ya cerrado "como si" fuera antes de su apertura. String y no date: viaja tal cual por el checkpointer.
    as_of_date: str | None
    turn: int
    # Control del flujo
    next_agent: NextAgent | None
    current_instruction: str
    step_count: int
    revision_counts: Annotated[dict[str, int], merge_counts]
    out_of_scope: bool
    # Artefactos (solo agregado)
    contributions: Annotated[list[Contribution], operator.add]
    findings: Annotated[list[Finding], operator.add]
    sources: Annotated[list[SourceRef], operator.add]
    requirements: Annotated[list[RequisitosLicitacion], operator.add]
    eligibility: Annotated[list[InformeElegibilidad], operator.add]
    calculations: Annotated[list[Calculo], operator.add]
    # Validación y respuesta
    validation: ValidationReport | None
    final_answer: str | None
    # HITL
    cost_estimate: CostEstimate | None
    pending_action: PendingAction | None
    approvals: Annotated[list[ApprovalRecord], operator.add]
    executed_action: Oportunidad | None
    rejected: bool


def initial_input(task: str, licitacion_id: str | None = None, as_of_date: date | None = None) -> dict[str, Any]:
    """Entrada de un turno. El resto del estado lo reinicia el nodo prepare_run,
    así un thread con turnos previos arranca limpio sin perder sus artefactos.

    Sin licitacion_id se conserva la del turno anterior: una repregunta ("¿y la
    garantía de cumplimiento?") sigue hablando de la misma licitación.
    """
    entrada: dict[str, Any] = {"messages": [HumanMessage(content=task)], "task": task}
    if licitacion_id:
        entrada["licitacion_id"] = licitacion_id
    # La fecha de referencia es de CADA run: sin as_of_date el turno usa hoy (no hereda la anterior,
    # para que una repregunta días después no quede anclada a una fecha vieja sin que nadie lo pida).
    entrada["as_of_date"] = as_of_date.isoformat() if as_of_date else None
    return entrada


def fecha_referencia(state: Mapping[str, Any], hoy: Callable[[], date] = date.today) -> date:
    """La fecha contra la que se miden los plazos: el as_of_date del run o, si no hay, hoy."""
    valor = state.get("as_of_date")
    return date.fromisoformat(valor) if valor else hoy()


# ---------------------------------------------------------------------------
# Lectura del estado (usada por supervisor, agentes, validación y HITL)
# ---------------------------------------------------------------------------
def turno(state: Mapping[str, Any]) -> int:
    return int(state.get("turn") or 0)


def del_turno[T: BaseModel](state: Mapping[str, Any], items: Iterable[T]) -> list[T]:
    t = turno(state)
    return [i for i in items if getattr(i, "turn", t) == t]


def contribuciones(state: Mapping[str, Any]) -> list[Contribution]:
    return del_turno(state, state.get("contributions") or [])


def ultima_contribucion(state: Mapping[str, Any], agent: str) -> Contribution | None:
    return next((c for c in reversed(contribuciones(state)) if c.agent == agent), None)


def indice_ultima(state: Mapping[str, Any], agentes: Iterable[str]) -> int:
    """Posición de la última contribución (del turno) de alguno de esos agentes; -1 si no hay."""
    nombres = set(agentes)
    return max((i for i, c in enumerate(contribuciones(state)) if c.agent in nombres), default=-1)


def hallazgos(state: Mapping[str, Any]) -> list[Finding]:
    return del_turno(state, state.get("findings") or [])


def licitacion_objetivo(state: Mapping[str, Any]) -> str | None:
    """La licitación en análisis: la pedida por el usuario o, si no, el ÚNICO pliego
    con hallazgos en este turno. Con varios pliegos no se adivina."""
    if state.get("licitacion_id"):
        return str(state["licitacion_id"])
    pliegos = {f.doc_id for f in hallazgos(state) if f.doc_type == "pliego"}
    return pliegos.pop() if len(pliegos) == 1 else None


def requisitos_vigentes(state: Mapping[str, Any], licitacion_id: str | None) -> RequisitosLicitacion | None:
    if not licitacion_id:
        return None
    return next((r for r in reversed(state.get("requirements") or []) if r.licitacion_id == licitacion_id), None)


def informe_vigente(state: Mapping[str, Any], licitacion_id: str | None) -> InformeElegibilidad | None:
    if not licitacion_id:
        return None
    return next((r for r in reversed(state.get("eligibility") or []) if r.licitacion_id == licitacion_id), None)


def calculos_de(state: Mapping[str, Any], licitacion_id: str | None) -> list[Calculo]:
    """Los cálculos de la ÚLTIMA corrida de elegibilidad de esa licitación (los anteriores quedaron viejos)."""
    todos = [c for c in state.get("calculations") or [] if c.licitacion_id == licitacion_id]
    ultimos: dict[str, Calculo] = {}
    for c in todos:
        ultimos[c.nombre] = c
    return list(ultimos.values())


def etiquetas_disponibles(state: Mapping[str, Any]) -> set[str]:
    return {s.etiqueta for s in state.get("sources") or []}


def _json(objetos: Iterable[BaseModel] | BaseModel | None, **kwargs: Any) -> str:
    if objetos is None:
        return "null"
    if isinstance(objetos, BaseModel):
        return objetos.model_dump_json(exclude_none=True, **kwargs)
    return json.dumps([o.model_dump(mode="json", exclude_none=True, **kwargs) for o in objetos], ensure_ascii=False)


def context_for(state: Mapping[str, Any], agent: AgentName) -> str:
    """Contexto MÍNIMO de cada especialista.

    NO se pasa `messages` (el historial crudo de todos los agentes): pasar todo
    "contamina" el contexto (el agente se distrae con razonamientos ajenos,
    repite trabajo, copia errores y gasta tokens). Cada uno recibe la consulta,
    la instrucción concreta del supervisor y SOLO los artefactos de su parte.
    """
    lid = licitacion_objetivo(state)
    partes = [
        f"CONSULTA DEL USUARIO:\n{state.get('task', '')}",
        f"INSTRUCCIÓN DEL SUPERVISOR:\n{state.get('current_instruction') or '(sin instrucción)'}",
    ]
    if lid:
        partes.append(f"LICITACIÓN EN ANÁLISIS: {lid}")
    if state.get("as_of_date"):
        partes.append(f"FECHA DE REFERENCIA DEL ANÁLISIS (as_of_date): {state['as_of_date']}")
    validacion: ValidationReport | None = state.get("validation")
    if validacion and validacion.turn == turno(state) and not validacion.passed and validacion.agent_to_refine == agent:
        partes.append("CORRECCIONES QUE PIDIÓ LA VALIDACIÓN:\n" + "\n".join([validacion.feedback, *validacion.issues]))

    requisitos = requisitos_vigentes(state, lid)
    if agent == "research":
        if ya := sorted({f.etiqueta for f in hallazgos(state)}):
            partes.append("PÁGINAS YA CITADAS EN HALLAZGOS (no repitas esas búsquedas):\n" + ", ".join(ya))
        if requisitos and requisitos.campos_faltantes:
            partes.append(
                "DATOS QUE NO ENCONTRÓ EL AGENTE DE REQUISITOS:\n"
                + "\n".join(f"- {c.campo}: {c.motivo}" for c in requisitos.campos_faltantes)
            )
    elif agent == "requirements":
        if requisitos:
            partes.append(f"REQUISITOS EXTRAÍDOS ANTES (corregí o completá):\n{_json(requisitos)}")
    elif agent == "eligibility":
        partes.append(f"REQUISITOS DEL PLIEGO (tu única fuente sobre la licitación):\n{_json(requisitos)}")
    elif agent == "synthesizer":
        partes.append(f"HALLAZGOS (findings):\n{_json(hallazgos(state))}")
        partes.append(f"REQUISITOS (requirements):\n{_json(requisitos, exclude={'citas'})}")
        if requisitos:
            partes.append(f"CITAS DE LOS REQUISITOS:\n{_json(requisitos.citas)}")
        partes.append(f"INFORME DE ELEGIBILIDAD (eligibility):\n{_json(informe_vigente(state, lid))}")
        partes.append(f"CÁLCULOS (calculations):\n{_json(calculos_de(state, lid))}")
        partes.append(
            "CITAS PERMITIDAS (solo estas páginas fueron consultadas):\n"
            + ", ".join(sorted(etiquetas_disponibles(state)))
        )
        if requisitos and requisitos.datos_portal:
            partes.append(
                "DATOS DEL PORTAL COMPR.AR (citalos con su etiqueta y su rótulo exactos):\n"
                + "\n".join(f"- {d.rotulo}: {d.valor} {d.etiqueta}" for d in requisitos.datos_portal)
            )
    return "\n\n".join(partes)
