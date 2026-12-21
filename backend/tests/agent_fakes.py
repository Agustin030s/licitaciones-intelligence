"""Dobles de prueba de los agentes: LLMs guionados, corpus en memoria y un escenario completo.

FakeLLM imita lo justo de un chat model:
- ainvoke/invoke -> `responder(mensajes)` decide el AIMessage (con o sin tool_calls);
- bind_tools -> se devuelve a sí mismo (las herramientas REALES se ejecutan igual);
- with_structured_output(schema) -> `estructurado(schema, mensajes)` devuelve el objeto.
Así se prueba el grafo completo sin API keys ni red.
"""

from __future__ import annotations

import itertools
import json
from collections.abc import Callable
from datetime import date
from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import RunnableLambda

from backend.agents.requirements_agent import ESQUEMAS_LLM, DatosPliego, ExperienciaPliego
from backend.agents.research_agent import HallazgoExtraido, SalidaInvestigacion
from backend.agents.state import SupervisorDecision
from backend.agents.validation import JuicioLLM
from backend.core.llm import LLMBundle
from backend.domain.company import PerfilEmpresa, load_company_profile
from backend.domain.licitacion import Cita, Plazos, RequisitoExperiencia, RequisitosLicitacion
from backend.rag.hybrid_retriever import tokenize_es
from backend.rag.models import DocumentInfo, NormativaSection, RetrievedChunk, SearchFilters
from backend.tools.search_tools import SearchToolkit

from .conftest import COMPANY_PROFILE, FIXTURES_DIR

_ids = itertools.count()
HOY = date(2027, 2, 1)
LID = "pliego-test-2026-001"
NORMA_DOC = "compendio-test"


# ---------------------------------------------------------------------------
# LLM simulado
# ---------------------------------------------------------------------------
class FakeLLM(BaseChatModel):
    responder: Any = None
    estructurado: Any = None
    llamadas: int = 0
    llamadas_estructuradas: int = 0

    @property
    def _llm_type(self) -> str:
        return "fake"

    def _generate(
        self, messages: list[BaseMessage], stop: Any = None, run_manager: Any = None, **kwargs: Any
    ) -> ChatResult:
        self.llamadas += 1
        mensaje = self.responder(messages) if self.responder else AIMessage(content="ok")
        return ChatResult(generations=[ChatGeneration(message=mensaje)])

    def bind_tools(self, tools: Any, **kwargs: Any) -> FakeLLM:  # type: ignore[override]
        return self

    def with_structured_output(self, schema: Any, **kwargs: Any) -> Any:  # type: ignore[override]
        def correr(entrada: Any) -> Any:
            self.llamadas_estructuradas += 1
            return self.estructurado(schema, entrada)

        return RunnableLambda(correr)


def llamada(nombre: str, args: dict[str, Any]) -> dict[str, Any]:
    return {"name": nombre, "args": args, "id": f"call_{next(_ids)}", "type": "tool_call"}


def es_inicio(mensajes: list[BaseMessage]) -> bool:
    """¿Primera llamada del bucle ReAct? (el último mensaje es el contexto humano)."""
    return isinstance(mensajes[-1], HumanMessage)


def guion_react(*llamadas_iniciales: dict[str, Any], final: str = "Listo.") -> Callable[[list[BaseMessage]], AIMessage]:
    """Primera vuelta: llama las herramientas dadas; después responde texto (fin del bucle)."""

    def responder(mensajes: list[BaseMessage]) -> AIMessage:
        if es_inicio(mensajes) and llamadas_iniciales:
            return AIMessage(content="", tool_calls=[{**c, "id": f"call_{next(_ids)}"} for c in llamadas_iniciales])
        return AIMessage(content=final)

    return responder


def supervisor_guionado(destinos: list[str], *, fuera_de_alcance: bool = False) -> FakeLLM:
    """Supervisor que propone los destinos en orden (y repite el último)."""
    pendientes = list(destinos)

    def estructurado(schema: Any, entrada: Any) -> SupervisorDecision:
        assert schema is SupervisorDecision
        destino = pendientes.pop(0) if len(pendientes) > 1 else pendientes[0]
        return SupervisorDecision(
            next_agent=destino,
            instruction=f"Instrucción para {destino}",  # type: ignore[arg-type]
            reasoning="guion de test",
            fuera_de_alcance=fuera_de_alcance,
        )

    return FakeLLM(estructurado=estructurado)


# ---------------------------------------------------------------------------
# Corpus en memoria
# ---------------------------------------------------------------------------
def cargar_corpus() -> dict[str, Any]:
    return json.loads((FIXTURES_DIR / "agents" / "corpus.json").read_text(encoding="utf-8"))


class FakeBuscador:
    """Busca por solapamiento de tokens (suficiente para que las herramientas devuelvan algo real)."""

    def __init__(self, corpus: dict[str, Any]) -> None:
        self.chunks: list[RetrievedChunk] = []
        self.llamadas: list[dict[str, Any]] = []
        for doc in corpus["documentos"]:
            for pagina, texto in doc["paginas"].items():
                meta = {
                    "doc_id": doc["doc_id"],
                    "doc_type": doc["doc_type"],
                    "page": int(pagina),
                    "norma": doc.get("norma"),
                    "section": None,
                }
                self.chunks.append(
                    RetrievedChunk(
                        chunk_id=f"{doc['doc_id']}:{pagina}:0",
                        text=texto,
                        metadata={k: v for k, v in meta.items() if v is not None},
                        score=0.0,
                    )
                )

    async def search(
        self, query: str, *, k: int | None = None, filters: SearchFilters | None = None, mode: Any = None
    ) -> list[RetrievedChunk]:
        self.llamadas.append({"query": query, "k": k, "filters": filters, "mode": mode})
        consulta = set(tokenize_es(query))
        candidatos = [c for c in self.chunks if filters is None or filters.matches(c.metadata)]
        puntuados = [(len(consulta & set(tokenize_es(c.text))), c) for c in candidatos]
        return [c.model_copy(update={"score": float(p)}) for p, c in sorted(puntuados, key=lambda x: -x[0]) if p > 0][
            : k or 5
        ]


class FakePaginas:
    def __init__(self, corpus: dict[str, Any]) -> None:
        self.docs = {d["doc_id"]: d for d in corpus["documentos"]}

    async def get_page(self, doc_id: str, page: int) -> str:
        from backend.core.errors import NotFoundError

        try:
            return str(self.docs[doc_id]["paginas"][str(page)])
        except KeyError as exc:
            raise NotFoundError(f"El documento '{doc_id}' no tiene texto en la página {page}.") from exc

    async def get_document(self, doc_id: str) -> DocumentInfo:
        from backend.core.errors import NotFoundError

        for info in await self.list_documents():
            if info.doc_id == doc_id:
                return info
        raise NotFoundError(f"No existe el documento {doc_id}.")

    async def list_documents(self) -> list[DocumentInfo]:
        infos = []
        for d in self.docs.values():
            paginas = [int(p) for p in d["paginas"]]
            secciones = (
                [NormativaSection(doc_id=d["doc_id"], norma=d["norma"], desde=min(paginas), hasta=max(paginas))]
                if d.get("norma")
                else []
            )
            infos.append(
                DocumentInfo(
                    doc_id=d["doc_id"],
                    doc_type=d["doc_type"],
                    source_file=f"{d['doc_id']}.pdf",
                    pages=max(paginas),
                    chunks=len(paginas),
                    sections=secciones,
                )
            )
        return infos


def toolkit() -> SearchToolkit:
    corpus = cargar_corpus()
    return SearchToolkit(buscador=FakeBuscador(corpus), paginas=FakePaginas(corpus))


def perfil() -> PerfilEmpresa:
    return load_company_profile(COMPANY_PROFILE)


# ---------------------------------------------------------------------------
# Escenario: "¿Nos conviene presentarnos a pliego-test-2026-001?"
# ---------------------------------------------------------------------------
CITA_GARANTIA = "constituir una garantía equivalente al cinco por ciento (5%) del monto total de la oferta"
CITA_PRESUPUESTO = "El presupuesto oficial asciende a $ 120.000.000,00"
CITA_EXPERIENCIA = "acreditar al menos dos (2) contratos de mesa de ayuda en el sector público"
CITA_APERTURA = "La apertura de las ofertas se realizará el 15/03/2027"
CITA_CUMPLIMIENTO = "Garantía de cumplimiento del contrato: diez por ciento (10%)"
CITA_NORMA = "Los oferentes deberán constituir garantía de mantenimiento de la oferta del cinco por ciento (5%)"

EXPERIENCIA = RequisitoExperiencia(
    descripcion="Dos contratos de mesa de ayuda en el sector público en los últimos 5 años, de $ 50.000.000 o más",
    rubro="mesa de ayuda",
    cantidad_minima_contratos=2,
    monto_minimo_ars=50_000_000,
    anios_ventana=5,
    sector_publico=True,
)


def requisitos(**cambios: Any) -> RequisitosLicitacion:
    base: dict[str, Any] = {
        "licitacion_id": LID,
        "objeto": "Mesa de ayuda",
        "monto_estimado_ars": 120_000_000,
        "garantia_oferta_pct": 5,
        "garantia_cumplimiento_pct": 10,
        "plazos": Plazos(fecha_apertura=date(2027, 3, 15), mantenimiento_oferta_dias=60),
        "experiencia_exigida": [EXPERIENCIA],
        "documentacion_requerida": ["Certificado ISO 9001 vigente"],
        "citas": [
            Cita(doc_id=LID, page=3, texto=CITA_GARANTIA),
            Cita(doc_id=LID, page=3, texto=CITA_PRESUPUESTO),
            Cita(doc_id=LID, page=5, texto=CITA_EXPERIENCIA),
            Cita(doc_id=LID, page=6, texto=CITA_APERTURA),
            Cita(doc_id=LID, page=6, texto=CITA_CUMPLIMIENTO),
        ],
    }
    base.update(cambios)
    return RequisitosLicitacion(**base)


def extraccion(schema: Any, **cambios: Any) -> Any:
    """Lo que devolvería el LLM en cada pedido del agente de requisitos (DatosPliego o
    ExperienciaPliego), armado desde requisitos() con los cambios pedidos, SIN las reglas del
    dominio: así un test puede simular un valor que el dominio rechaza."""
    base = requisitos().model_dump(mode="json")
    base.update({**base.pop("plazos"), **cambios})
    if schema is ExperienciaPliego:
        return ExperienciaPliego.model_validate(
            {"experiencia_exigida": base["experiencia_exigida"], "citas": base["citas"]}
        )
    return DatosPliego.model_validate({k: base.get(k) for k in DatosPliego.model_fields})


RESPUESTA_OK = (
    f"Recomendación: PRESENTARSE (puntaje 100/100). La garantía de oferta es del 5 % [{LID} p.3] sobre un "
    f"presupuesto oficial de $ 120.000.000,00 [{LID} p.3], es decir $ 6.000.000,00; la de cumplimiento es del "
    f"10 % [{LID} p.6], $ 12.000.000,00. La apertura es el 15/03/2027 [{LID} p.6], dentro de 42 días. "
    f"La empresa acredita 2 antecedentes de mesa de ayuda [{LID} p.5]. El Decreto 1030/2016 fija la garantía "
    f"de oferta en el 5 % [{NORMA_DOC} p.80]."
)


def estructurado_escenario(schema: Any, entrada: Any) -> Any:
    if schema is SalidaInvestigacion:
        return SalidaInvestigacion(
            findings=[
                HallazgoExtraido(claim="La garantía de oferta es del 5 %.", quote=CITA_NORMA, doc_id=NORMA_DOC, page=80)
            ],
            resumen="Garantía de oferta del Decreto 1030/2016.",
            sin_resultados=False,
        )
    if schema in ESQUEMAS_LLM:
        return extraccion(schema)
    if schema is JuicioLLM:
        return JuicioLLM(completitud=5, grounding=5, claridad=5, issues=[], agent_to_refine="ninguno", feedback="")
    raise AssertionError(f"Schema inesperado: {schema}")


def llms_escenario(
    supervisor: FakeLLM | None = None,
    respuestas: list[str] | None = None,
    estructurado: Callable[[Any, Any], Any] = estructurado_escenario,
) -> LLMBundle:
    """Bundle completo del escenario. `respuestas`: lo que redacta el sintetizador en cada vuelta."""
    textos = list(respuestas or [RESPUESTA_OK])

    def sintetizar(mensajes: list[BaseMessage]) -> AIMessage:
        return AIMessage(content=textos.pop(0) if len(textos) > 1 else textos[0])

    return LLMBundle(
        supervisor=supervisor or supervisor_guionado(["research", "requirements", "eligibility", "synthesizer"]),
        synthesizer=FakeLLM(responder=sintetizar),
        researcher=FakeLLM(
            responder=guion_react(llamada("buscar_en_normativa", {"consulta": "garantía de mantenimiento de oferta"})),
            estructurado=estructurado,
        ),
        requirements=FakeLLM(
            responder=guion_react(
                llamada("buscar_en_pliegos", {"consulta": "garantía presupuesto oficial"}),
                llamada("leer_pagina", {"doc_id": LID, "page": 5}),
                llamada("leer_pagina", {"doc_id": LID, "page": 6}),
            ),
            estructurado=estructurado,
        ),
        eligibility=FakeLLM(
            responder=guion_react(
                llamada("calcular_garantia", {"monto_ars": 120_000_000, "porcentaje": 5, "concepto": "oferta"}),
                llamada("comparar_experiencia", {"requisito": EXPERIENCIA.model_dump(mode="json")}),
            )
        ),
        judge=FakeLLM(estructurado=estructurado),
    )
