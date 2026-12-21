"""Sintetizador: redacta la respuesta final SOLO con los artefactos del estado.

No tiene herramientas: si un dato no está en hallazgos, requisitos, elegibilidad
o cálculos, no lo puede buscar ni inventar; tiene que decir que no lo tiene.
Cada dato lleva su cita [doc_id p.N] y la validación lo controla después.
"""

from __future__ import annotations

from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from backend.core.llm import ensure_not_refused
from backend.domain.licitacion import extraer_citas

from .base import Nodo, agente_iniciado, agente_terminado, emit
from .state import Contribution, context_for, turno

SYSTEM_PROMPT = """Sos el SINTETIZADOR del Analista de Licitaciones de Andes Tecnología S.A. Redactás la
respuesta final para el equipo comercial, en español rioplatense, clara y breve.

Reglas (la validación las controla y rechaza la respuesta si no se cumplen):
1. Usá SOLO los datos de los artefactos (hallazgos, requisitos, informe de elegibilidad y cálculos).
2. Después de cada dato tomado de un documento poné su cita con el formato EXACTO [doc_id p.N],
   usando solo las CITAS PERMITIDAS.
3. Cada cifra (montos, porcentajes, días, puntaje) tiene que copiarse de los requisitos, de los
   cálculos o de una cita textual. No hagas cuentas: si un número no está calculado, no lo des.
4. Si hay informe de elegibilidad, escribí la recomendación con su código literal
   (PRESENTARSE, PRESENTARSE_CON_RIESGOS o NO_PRESENTARSE), el puntaje y las brechas principales.
5. Si falta información, decí exactamente qué falta ("no tengo esa información en los documentos").
6. Ante datos que no coinciden: el texto del documento manda sobre los datos del portal, éstos sobre
   lo calculado, y lo calculado sobre cualquier redacción.
7. Datos del portal COMPR.AR (si los hay): copiá el valor EXACTO y citalo con su etiqueta, por ejemplo
   "apertura: 2025-08-12 [COMPR.AR 81-0014-LPU25 (metadata.csv)]". El monto adjudicado se escribe siempre
   como "monto adjudicado (referencia histórica)": NUNCA lo presentes como monto estimado.
8. Si el informe dice proceso_cerrado=true, empezá con "Proceso cerrado: análisis retrospectivo" y aclará
   que la apertura ya pasó respecto de la fecha de referencia (no es un incumplimiento de la empresa).

Formato: un párrafo de respuesta directa y, si hace falta, viñetas cortas. Sin títulos largos."""


def crear_nodo_synthesizer(llm: Any) -> Nodo:
    async def synthesizer(state: dict[str, Any]) -> dict[str, Any]:
        t, paso = turno(state), state.get("step_count", 0)
        t0 = agente_iniciado("synthesizer", state.get("current_instruction"))
        respuesta = ensure_not_refused(
            await llm.ainvoke(
                [
                    SystemMessage(content=SYSTEM_PROMPT),
                    HumanMessage(content=context_for(state, "synthesizer")),
                ]
            )
        )
        texto = respuesta.text.strip()
        citas = sorted({f"[{d} p.{p}]" for d, p in extraer_citas(texto)})
        for doc_id, page in sorted(set(extraer_citas(texto))):
            emit({"type": "citation", "doc_id": doc_id, "page": page})
        resumen = f"Respuesta redactada ({len(texto)} caracteres, {len(citas)} cita(s))."
        agente_terminado("synthesizer", t0, resumen)
        return {
            "final_answer": texto,
            "contributions": [Contribution(agent="synthesizer", turn=t, step=paso, summary=resumen, sources=citas)],
            "messages": [AIMessage(content=texto, name="synthesizer")],
        }

    return synthesizer
