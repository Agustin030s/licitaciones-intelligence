"""Piezas comunes de los especialistas (reutilizadas y adaptadas del M7).

Patrón de cada especialista con herramientas, en dos fases:
1. Bucle ReAct (razonar -> llamar herramienta -> observar) con SUS herramientas.
2. Extracción estructurada: con lo observado se pide al LLM un objeto Pydantic.
   Después el CÓDIGO lo contrasta con lo que devolvieron las herramientas
   (grounding): una cita que no aparece en una observación real se descarta.

Eventos: los nodos publican eventos de dominio (agent.started, tool.called...)
con `get_stream_writer()`. El worker (fase 4) los lee con stream_mode="custom",
les agrega el run_id y los reenvía por SSE. Fuera de un run del grafo (tests de
funciones sueltas) emit() no hace nada.
"""

from __future__ import annotations

import logging
import re
import time
import unicodedata
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from langchain.agents import create_agent
from langchain_core.exceptions import ModelInvalidRequestError
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.tools import BaseTool
from langgraph.config import get_stream_writer
from langgraph.errors import GraphRecursionError

from backend.core.config import Settings
from backend.core.llm import structured
from backend.domain.company import normalizar
from backend.tools.base import ToolOutput
from backend.tools.search_tools import PaginaLeida, ResultadoBusqueda

from .state import SourceRef

logger = logging.getLogger(__name__)

# Firma de un nodo del grafo. Recibe el estado como dict (los helpers leen con .get) y
# devuelve SOLO las claves que actualiza.
Nodo = Callable[..., Awaitable[dict[str, Any]]]


# ---------------------------------------------------------------------------
# Eventos
# ---------------------------------------------------------------------------
def emit(evento: dict[str, Any]) -> None:
    """Publica un evento en el stream "custom" del grafo (no-op fuera de un run)."""
    try:
        writer = get_stream_writer()
    except (RuntimeError, KeyError):  # llamado fuera de un nodo (tests unitarios)
        return
    writer(evento)


def agente_iniciado(agent: str, instruction: str | None = None) -> float:
    emit({"type": "agent.started", "agent": agent, "instruction": instruction})
    return time.perf_counter()


def agente_terminado(agent: str, t0: float, summary: str) -> None:
    emit(
        {
            "type": "agent.finished",
            "agent": agent,
            "duration_ms": int((time.perf_counter() - t0) * 1000),
            "summary": summary[:300],
        }
    )


# ---------------------------------------------------------------------------
# Bucle ReAct
# ---------------------------------------------------------------------------
@dataclass
class Observacion:
    herramienta: str
    args: dict[str, Any]
    artifact: Any
    ok: bool


@dataclass
class EjecucionReAct:
    mensajes: list[BaseMessage] = field(default_factory=list)
    observaciones: list[Observacion] = field(default_factory=list)
    pasos: int = 0  # llamadas al LLM dentro del bucle
    cortado: bool = False  # se alcanzó el límite de pasos internos

    @property
    def herramientas_usadas(self) -> list[str]:
        return [o.herramienta for o in self.observaciones]

    def artefactos[T](self, tipo: type[T]) -> list[T]:
        return [o.artifact for o in self.observaciones if isinstance(o.artifact, tipo)]


def _resumen_salida(artifact: Any) -> tuple[bool, str]:
    if isinstance(artifact, ResultadoBusqueda):
        return artifact.ok, artifact.error or f"{len(artifact.fragmentos)} fragmentos"
    if isinstance(artifact, ToolOutput):
        return artifact.ok, artifact.error or "ok"
    return True, ""


async def ejecutar_react(
    agent: str, llm: Any, tools: Sequence[BaseTool], system_prompt: str, contexto: str, max_pasos: int
) -> EjecucionReAct:
    """Corre el bucle ReAct (langchain.agents.create_agent) con un techo de pasos.

    Cada paso es una llamada al LLM + la ejecución de sus herramientas (2
    supersteps del subgrafo): recursion_limit = 2 * max_pasos + 1. Si se llega al
    techo NO se pierde lo hecho: se usa el último estado observado.
    """
    react = create_agent(llm, list(tools), system_prompt=system_prompt)
    ejecucion = EjecucionReAct()
    vistos = 0
    llamadas: dict[str, tuple[str, dict[str, Any], float]] = {}
    try:
        async for valores in react.astream(
            {"messages": [HumanMessage(content=contexto)]},
            config={"recursion_limit": 2 * max_pasos + 1},
            stream_mode="values",
        ):
            mensajes: list[BaseMessage] = valores.get("messages", [])
            for m in mensajes[vistos:]:
                if isinstance(m, AIMessage):
                    ejecucion.pasos += 1
                    for tc in m.tool_calls:
                        llamadas[tc["id"] or ""] = (tc["name"], tc["args"], time.perf_counter())
                        emit({"type": "tool.called", "agent": agent, "tool": tc["name"], "args": tc["args"]})
                elif isinstance(m, ToolMessage):
                    nombre, args, t0 = llamadas.get(m.tool_call_id, (m.name or "?", {}, time.perf_counter()))
                    ok, resumen = _resumen_salida(m.artifact)
                    ok = ok and m.status != "error"
                    ejecucion.observaciones.append(Observacion(nombre, args, m.artifact, ok))
                    emit(
                        {
                            "type": "tool.result",
                            "agent": agent,
                            "tool": nombre,
                            "ok": ok,
                            "summary": resumen,
                            "duration_ms": int((time.perf_counter() - t0) * 1000),
                        }
                    )
            vistos = len(mensajes)
            ejecucion.mensajes = mensajes
    except GraphRecursionError:
        ejecucion.cortado = True
        logger.warning("%s alcanzó su límite de %d pasos internos.", agent, max_pasos)
    return ejecucion


def observaciones_como_texto(ejecucion: EjecucionReAct, max_chars: int = 60_000) -> str:
    """Lo que devolvieron las herramientas, en texto, para la fase de extracción."""
    bloques = []
    for o in ejecucion.observaciones:
        cuerpo = (
            o.artifact.model_dump_json(exclude_none=True) if isinstance(o.artifact, ToolOutput) else str(o.artifact)
        )
        bloques.append(f"### {o.herramienta}({o.args})\n{cuerpo}")
    return ("\n\n".join(bloques) or "(no se llamó a ninguna herramienta)")[:max_chars]


async def extraer[T](
    llm: Any, schema: type[T], mensajes: list[BaseMessage], settings: Settings
) -> tuple[T | None, str | None]:
    """Salida estructurada con UN reintento. Si falla dos veces devuelve (None, error):
    el nodo degrada a "sin resultados" en vez de tumbar el grafo, y decide el supervisor."""
    error = None
    for intento in (1, 2):
        try:
            return await structured(llm, schema, settings).ainvoke(mensajes), None
        except Exception as exc:  # salida mal formada, truncada o inválida para el schema
            error = f"{type(exc).__name__}: {str(exc)[:300]}"
            logger.warning("Extracción de %s falló (intento %d): %s", schema.__name__, intento, error)
            if isinstance(exc, ModelInvalidRequestError):
                break  # un 400 (p. ej. "Schema is too complex") se repite igual: reintentar solo cuesta
    return None, error


# ---------------------------------------------------------------------------
# Grounding: ¿lo que dice el LLM está en lo que devolvieron las herramientas?
# ---------------------------------------------------------------------------
_COMILLAS = re.compile(r"[\"“”‘’«»*_`]")
_ELIPSIS = re.compile(r"\.\.\.|…|\[\.\.\.\]")
MIN_TRAMO = 12


def normalizar_texto(texto: str) -> str:
    """Para comparar citas: sin tildes, minúsculas, sin comillas y con espacios simples.

    pypdf corta palabras con guion al final de línea ("contrata-\\nción"): se unen.
    """
    texto = unicodedata.normalize("NFKC", texto)
    texto = re.sub(r"(\w)-\s*\n\s*(\w)", r"\1\2", texto)
    return normalizar(_COMILLAS.sub("", texto)).strip(" .;:,")


def paginas_observadas(ejecucion: EjecucionReAct) -> dict[tuple[str, int], str]:
    """(doc_id, página) -> texto normalizado de TODO lo que las herramientas devolvieron de esa página."""
    textos: dict[tuple[str, int], list[str]] = {}
    for r in ejecucion.artefactos(ResultadoBusqueda):
        for f in r.fragmentos:
            textos.setdefault((f.doc_id, f.page), []).append(f.texto)
    for p in ejecucion.artefactos(PaginaLeida):
        if p.ok:
            textos.setdefault((p.doc_id, p.page), []).append(p.texto)
    return {clave: normalizar_texto(" ".join(partes)) for clave, partes in textos.items()}


def fuentes_observadas(ejecucion: EjecucionReAct, turn: int) -> list[SourceRef]:
    tipos: dict[tuple[str, int], str | None] = {}
    for r in ejecucion.artefactos(ResultadoBusqueda):
        for f in r.fragmentos:
            tipos[(f.doc_id, f.page)] = f.doc_type
    for p in ejecucion.artefactos(PaginaLeida):
        if p.ok:
            tipos.setdefault((p.doc_id, p.page), None)
    return [SourceRef(doc_id=d, page=p, doc_type=t, turn=turn) for (d, p), t in sorted(tipos.items())]


def cita_verificada(cita: str, texto_pagina: str | None) -> bool:
    """La cita debe aparecer LITERALMENTE (normalizada) en esa página.

    Se aceptan elipsis ("...") si cada tramo aparece por separado; cada tramo
    debe tener al menos 12 caracteres para que no valga cualquier palabra suelta.
    """
    if not texto_pagina:
        return False
    tramos = [normalizar_texto(t) for t in _ELIPSIS.split(cita)]
    tramos = [t for t in tramos if t]
    return bool(tramos) and all(len(t) >= MIN_TRAMO and t in texto_pagina for t in tramos)
