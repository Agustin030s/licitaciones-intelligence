"""Investigador: busca en pliegos y normativa y devuelve hallazgos con CITA TEXTUAL.

Toda afirmación lleva su cita (texto copiado + documento + página). El código
descarta cualquier hallazgo cuya cita no aparezca en la página que devolvió una
herramienta: el LLM no puede "recordar" un artículo que nadie leyó.
"""

from __future__ import annotations

from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from pydantic import BaseModel, Field

from backend.core.config import Settings
from backend.tools.search_tools import SearchToolkit

from .base import (
    Nodo,
    agente_iniciado,
    agente_terminado,
    cita_verificada,
    ejecutar_react,
    extraer,
    fuentes_observadas,
    observaciones_como_texto,
    paginas_observadas,
)
from .state import Contribution, Finding, context_for, turno

SYSTEM_PROMPT = """Sos el INVESTIGADOR de un equipo que analiza licitaciones públicas argentinas para
Andes Tecnología S.A. Buscás información en los pliegos (COMPR.AR) y en la normativa de compras
(Decreto 1023/2001, Decreto 1030/2016, Pliego Único de Bases y Condiciones Generales, RG AFIP 4164/2017).

Herramientas:
- buscar_en_pliegos: preguntas en lenguaje natural sobre un pliego (filtrá por licitacion_id si lo sabés).
- buscar_en_normativa: preguntas en lenguaje natural sobre la normativa.
- buscar_referencia_exacta: referencias LITERALES ("artículo 78", "1030/16", un número de proceso).
- leer_pagina: el texto completo de una página, para VERIFICAR antes de afirmar.

Reglas:
- Hacé búsquedas concretas y pocas (2 a 5). Si un fragmento parece relevante pero está cortado, leé la página.
- No afirmes nada que no hayas leído en un resultado de herramienta.
- Si no encontrás la información, decilo: no la completes con conocimiento propio."""

EXTRACTION_PROMPT = """Con los RESULTADOS DE HERRAMIENTAS de abajo, listá los hallazgos que responden a la
instrucción. Cada hallazgo:
- claim: la afirmación, en una oración;
- quote: un fragmento COPIADO LITERALMENTE del resultado (sin parafrasear; podés cortar con "...");
- doc_id y page: los del fragmento o la página de donde copiaste la cita.
Si los resultados no contienen la información pedida, devolvé findings vacío y sin_resultados=true."""


class HallazgoExtraido(BaseModel):
    claim: str = Field(description="La afirmación, en una oración.")
    quote: str = Field(description="Fragmento copiado LITERALMENTE de un resultado de herramienta.")
    doc_id: str
    page: int


class SalidaInvestigacion(BaseModel):
    findings: list[HallazgoExtraido]
    resumen: str = Field(description="Qué se encontró y qué no, en 1 a 3 oraciones.")
    sin_resultados: bool = Field(description="True si no se encontró la información pedida.")


def crear_nodo_research(llm: Any, toolkit: SearchToolkit | None, settings: Settings) -> Nodo:
    async def research(state: dict[str, Any]) -> dict[str, Any]:
        if toolkit is None:
            raise RuntimeError("El investigador necesita las herramientas de búsqueda (SearchToolkit).")
        t, paso = turno(state), state.get("step_count", 0)
        t0 = agente_iniciado("research", state.get("current_instruction"))
        contexto = context_for(state, "research")
        ejecucion = await ejecutar_react(
            "research", llm, toolkit.tools(), SYSTEM_PROMPT, contexto, settings.max_agent_steps
        )

        salida, error = (None, None)
        if ejecucion.observaciones:
            salida, error = await extraer(
                llm,
                SalidaInvestigacion,
                [
                    SystemMessage(content=EXTRACTION_PROMPT),
                    HumanMessage(
                        content=f"{contexto}\n\nRESULTADOS DE HERRAMIENTAS:\n{observaciones_como_texto(ejecucion)}"
                    ),
                ],
                settings,
            )

        paginas = paginas_observadas(ejecucion)
        tipos = {(s.doc_id, s.page): s.doc_type for s in fuentes_observadas(ejecucion, t)}
        findings: list[Finding] = []
        descartados: list[str] = []
        for h in salida.findings if salida else []:
            if cita_verificada(h.quote, paginas.get((h.doc_id, h.page))):
                findings.append(
                    Finding(
                        claim=h.claim,
                        quote=h.quote,
                        doc_id=h.doc_id,
                        page=h.page,
                        doc_type=tipos.get((h.doc_id, h.page)),
                        turn=t,
                    )
                )
            else:
                descartados.append(f"[{h.doc_id} p.{h.page}] {h.claim[:80]}")

        sin_resultados = not findings
        if error:
            resumen = f"No se pudieron estructurar los hallazgos ({error[:120]})."
        elif salida:
            resumen = salida.resumen
        else:
            resumen = "No se llamó a ninguna herramienta: no hay hallazgos."
        if descartados:
            resumen += f" Se descartaron {len(descartados)} hallazgo(s) cuya cita no figura en la página."
        contribucion = Contribution(
            agent="research",
            turn=t,
            step=paso,
            summary=resumen,
            data={
                "sin_resultados": sin_resultados,
                "descartados": descartados,
                "herramientas": ejecucion.herramientas_usadas,
                "pasos_llm": ejecucion.pasos,
                "cortado": ejecucion.cortado,
                "error": error,
            },
            sources=sorted({f.etiqueta for f in findings}),
        )
        agente_terminado("research", t0, resumen)
        return {
            "findings": findings,
            "sources": fuentes_observadas(ejecucion, t),
            "contributions": [contribucion],
            "messages": [AIMessage(content=f"[research] {resumen}", name="research")],
        }

    return research
