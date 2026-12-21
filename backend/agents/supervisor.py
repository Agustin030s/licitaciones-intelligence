"""Supervisor: decide QUIÉN trabaja a continuación (topología jerárquica).

En cada turno:
1. Arma un RESUMEN estructurado del estado (no el historial crudo).
2. Paradas duras en código, sin gastar LLM: validación aprobada, límite de
   pasos y "hay una respuesta nueva sin validar".
3. Si no aplica ninguna, el LLM (Sonnet) elige el próximo agente con una
   instrucción concreta, guiado por una rúbrica de suficiencia.
4. GUARDRAILS DETERMINISTAS: el código corrige la decisión si viola una regla
   (orden imposible, agente sin revisiones, conflicto sin resolver, terminar sin
   validar). El LLM puede equivocarse; las reglas de parada no.

Así el grafo siempre termina: MAX_STEPS y MAX_REVISIONS acotan el bucle y el
recursion_limit queda como última red de seguridad. MAX_STEPS cuenta decisiones que
ejecutan un agente: en el paso MAX_STEPS solo se permite sintetizar y en el siguiente
se termina (esa última decisión no ejecuta a nadie).

Conflictos entre fuentes: texto del documento > resultado calculado > prosa del
LLM. Cada conflicto detectado se registra en contributions (agent="supervisor",
data.conflicto) y se resuelve UNA vez: si persiste, manda el texto.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from backend.core.config import Settings
from backend.core.llm import structured
from backend.rag.models import PliegoMetadata

from .base import Nodo, agente_iniciado, agente_terminado
from .numbers import coincide
from .state import (
    SPECIALISTS,
    Contribution,
    NextAgent,
    SupervisorDecision,
    ValidationReport,
    calculos_de,
    contribuciones,
    hallazgos,
    indice_ultima,
    informe_vigente,
    licitacion_objetivo,
    requisitos_vigentes,
    turno,
    ultima_contribucion,
)
from .validation import answer_id

logger = logging.getLogger(__name__)

PRECEDENCIA = "texto del documento > resultado calculado > redacción del LLM"
NO_INFO = (
    "No tengo esa información. Puedo responder sobre los pliegos de licitaciones públicas indexados "
    "(COMPR.AR), la normativa de compras de la Administración Pública Nacional y la elegibilidad de "
    "Andes Tecnología S.A. para presentarse."
)

SYSTEM_PROMPT = f"""Sos el SUPERVISOR del Analista de Licitaciones Públicas de Andes Tecnología S.A. No hacés
el trabajo: decidís QUIÉN trabaja a continuación y le das una instrucción ESPECÍFICA.

Agentes:
- research: busca en pliegos y normativa y devuelve hallazgos con cita textual.
- requirements: extrae los requisitos estructurados de UNA licitación (garantías, plazos, experiencia...).
- eligibility: cruza los requisitos con el perfil de la empresa (cálculos con herramientas) y recomienda.
- synthesizer: redacta la respuesta final con citas, solo con los artefactos.
- validation: controla la respuesta (reglas + juez). Siempre antes de terminar.
- finish: solo cuando la validación aprobó la respuesta actual.

Rúbrica de suficiencia:
- Pregunta sobre normativa o sobre un dato puntual de un pliego: alcanza con hallazgos de research.
- Pregunta de requisitos de una licitación: hacen falta los requisitos extraídos (requirements).
- "¿Nos conviene / podemos presentarnos?": requisitos + informe de elegibilidad (eligibility).
- Síntesis: ¿responde TODAS las partes de la pregunta con citas?
Orden típico: research (si no se sabe qué pliego es) -> requirements -> eligibility -> synthesizer -> validation.
Si ya hay requisitos o informe de un turno anterior para la misma licitación, reusalos: no repitas trabajo.
Si research informa que no hay información, no lo reenvíes: pasá a synthesizer para que lo diga.
Si la validación falló, volvé al agente indicado con una instrucción de refinamiento precisa.

fuera_de_alcance=true SOLO si la consulta no trata de licitaciones públicas, normativa de compras ni de la
empresa (ej. el clima, una receta). Precedencia ante conflictos: {PRECEDENCIA}."""


# ---------------------------------------------------------------------------
# Lectura del estado
# ---------------------------------------------------------------------------
def trabajo_nuevo_tras_sintesis(state: Mapping[str, Any]) -> bool:
    """¿Hubo investigación, requisitos o elegibilidad DESPUÉS de la última redacción?"""
    return indice_ultima(state, ("research", "requirements", "eligibility")) > indice_ultima(state, ("synthesizer",))


def respuesta_validada(state: Mapping[str, Any]) -> bool:
    """¿El último reporte de validación es de este turno y corresponde a la respuesta ACTUAL?"""
    v = state.get("validation")
    return (
        bool(state.get("final_answer"))
        and v is not None
        and v.turn == turno(state)
        and v.answer_id == answer_id(state.get("final_answer"))
    )


def ya_actuo(state: Mapping[str, Any], agente: str) -> bool:
    return ultima_contribucion(state, agente) is not None


def disponible(state: Mapping[str, Any], agente: str, settings: Settings) -> bool:
    """Un especialista que ya actuó en este turno solo vuelve si le quedan revisiones."""
    if agente not in SPECIALISTS or not ya_actuo(state, agente):
        return True
    revisiones: dict[str, int] = state.get("revision_counts") or {}
    return revisiones.get(agente, 0) < settings.max_revisions


@dataclass(frozen=True)
class Conflicto:
    clave: str
    descripcion: str
    agente: str
    instruccion: str


def _indice_global(state: Mapping[str, Any], agente: str, licitacion_id: str) -> int:
    """Posición (en TODOS los turnos) del último aporte de un agente sobre esa licitación."""
    todas = state.get("contributions") or []
    return max(
        (
            i
            for i, c in enumerate(todas)
            if c.agent == agente and c.data.get("licitacion_id") == licitacion_id and not c.data.get("error")
        ),
        default=-1,
    )


def detectar_conflictos(state: Mapping[str, Any], pliegos: Mapping[str, PliegoMetadata]) -> list[Conflicto]:
    """Conflictos entre fuentes que todavía no se intentaron resolver en este turno."""
    registrados = {c.data.get("conflicto") for c in contribuciones(state) if c.agent == "supervisor"}
    lid = licitacion_objetivo(state)
    req = requisitos_vigentes(state, lid)
    conflictos: list[Conflicto] = []
    if lid is None or req is None:
        return []

    # a) Requisitos extraídos vs. datos cargados de COMPR.AR: se relee el TEXTO del pliego.
    meta = pliegos.get(lid)
    if meta is not None:
        for nombre, extraido, publicado in (
            ("garantia_oferta_pct", req.garantia_oferta_pct, meta.garantia_oferta_pct),
            ("garantia_cumplimiento_pct", req.garantia_cumplimiento_pct, meta.garantia_cumplimiento_pct),
        ):
            if extraido is not None and publicado is not None and not coincide({extraido}, [publicado]):
                conflictos.append(
                    Conflicto(
                        clave=f"{nombre}:{lid}:{extraido}:{publicado}",
                        descripcion=f"{nombre}: el pliego extraído dice {extraido} % y COMPR.AR informa {publicado} %",
                        agente="requirements",
                        instruccion=f"Verificá con leer_pagina el porcentaje de "
                        f"{nombre.replace('_pct', '').replace('_', ' ')} "
                        f"en el TEXTO del pliego {lid} y citalo literalmente. COMPR.AR informa {publicado} %; "
                        f"si el texto dice otra cosa, manda el texto.",
                    )
                )

    # b) Informe de elegibilidad hecho con requisitos que después cambiaron: hay que recalcular.
    informe = informe_vigente(state, lid)
    i_req, i_eleg = _indice_global(state, "requirements", lid), _indice_global(state, "eligibility", lid)
    if informe is not None and i_req > i_eleg >= 0:
        conflictos.append(
            Conflicto(
                clave=f"elegibilidad_desactualizada:{lid}:{i_req}",
                descripcion=f"El informe de elegibilidad de {lid} es anterior a los requisitos vigentes",
                agente="eligibility",
                instruccion="Los requisitos del pliego cambiaron: recalculá la elegibilidad con los "
                "requisitos vigentes "
                "(el texto del documento manda sobre los cálculos anteriores).",
            )
        )
    return [c for c in conflictos if c.clave not in registrados]


def resumen_estado(state: Mapping[str, Any], settings: Settings) -> str:
    """Resumen estructurado (no el historial crudo) para que el LLM decida."""
    lid = licitacion_objetivo(state)
    req = requisitos_vigentes(state, lid)
    informe = informe_vigente(state, lid)
    v = state.get("validation")
    revisiones = state.get("revision_counts") or {}
    resumen: dict[str, Any] = {
        "consulta": state.get("task"),
        "paso_actual": f"{state.get('step_count', 0) + 1} de {settings.max_steps}",
        "licitacion_en_analisis": lid,
        "aportes_de_este_turno": [
            f"[paso {c.step}] {c.agent}: {c.summary}" for c in contribuciones(state) if c.agent != "supervisor"
        ],
        "hallazgos": sorted({f"{f.etiqueta} {f.claim[:100]}" for f in hallazgos(state)}),
        "requisitos": None
        if req is None
        else {
            "citas": len(req.citas),
            "campos_faltantes": [c.campo for c in req.campos_faltantes],
            "monto_estimado_ars": req.monto_estimado_ars,
            "garantia_oferta_pct": req.garantia_oferta_pct,
        },
        "elegibilidad": None
        if informe is None
        else {
            "recomendacion": informe.recomendacion.value,
            "puntaje": informe.puntaje,
            "brechas": len(informe.brechas),
        },
        "calculos": sorted(c.nombre for c in calculos_de(state, lid)),
        "hay_respuesta": bool(state.get("final_answer")),
        "trabajo_nuevo_desde_la_ultima_respuesta": trabajo_nuevo_tras_sintesis(state)
        if state.get("final_answer")
        else None,
        "ultima_validacion": None
        if v is None or v.turn != turno(state)
        else {
            "aprobada": v.passed,
            "corresponde_a_la_respuesta_actual": respuesta_validada(state),
            "problemas": v.issues[:6],
            "agente_a_refinar": v.agent_to_refine,
            "scores": v.scores,
        },
        "revisiones": {a: f"{revisiones.get(a, 0)}/{settings.max_revisions}" for a in SPECIALISTS},
        "agentes_sin_revisiones": [a for a in SPECIALISTS if not disponible(state, a, settings)],
    }
    return json.dumps(resumen, ensure_ascii=False, indent=1)


# ---------------------------------------------------------------------------
# Decisiones deterministas
# ---------------------------------------------------------------------------
def _busqueda_vacia_sin_novedades(state: Mapping[str, Any]) -> bool:
    research = ultima_contribucion(state, "research")
    if research is None or not research.data.get("sin_resultados"):
        return False
    ultima = indice_ultima(state, ("research",))
    v = state.get("validation")
    pide_validacion = (
        v is not None
        and v.turn == turno(state)
        and v.agent_to_refine == "research"
        and indice_ultima(state, ("validation",)) > ultima
    )
    return not (indice_ultima(state, ("requirements",)) > ultima or pide_validacion)


def _decision(next_agent: NextAgent, reasoning: str, instruction: str = "") -> SupervisorDecision:
    return SupervisorDecision(next_agent=next_agent, instruction=instruction, reasoning=reasoning)


def siguiente_en_cadena(state: Mapping[str, Any], settings: Settings) -> NextAgent:
    """Lo que corresponde cuando el agente elegido no puede actuar."""
    if (not state.get("final_answer") or trabajo_nuevo_tras_sintesis(state)) and disponible(
        state, "synthesizer", settings
    ):
        return "synthesizer"
    if state.get("final_answer") and not respuesta_validada(state):
        return "validation"
    v: ValidationReport | None = state.get("validation")
    if v and not v.passed and v.agent_to_refine and disponible(state, v.agent_to_refine, settings):
        return v.agent_to_refine
    return "finish"


def decision_forzada(state: Mapping[str, Any], paso: int, settings: Settings) -> tuple[SupervisorDecision, str] | None:
    """Paradas duras: se deciden en código, sin consultar al LLM."""
    v = state.get("validation")
    if respuesta_validada(state) and v is not None and v.passed:
        return _decision("finish", "La validación aprobó la respuesta actual."), "validacion_aprobada"
    if paso >= settings.max_steps:
        sin_sintetizar = not state.get("final_answer") or trabajo_nuevo_tras_sintesis(state)
        if paso == settings.max_steps and sin_sintetizar and disponible(state, "synthesizer", settings):
            return _decision(
                "synthesizer",
                f"Límite de pasos ({settings.max_steps}): se sintetiza con lo disponible.",
                "Se alcanzó el límite de pasos: redactá la mejor respuesta posible con lo que hay y "
                "aclarás qué quedó sin resolver.",
            ), "max_steps"
        return _decision(
            "finish", f"Límite de pasos ({settings.max_steps}) alcanzado: se termina con advertencia."
        ), "max_steps"
    if state.get("final_answer") and not respuesta_validada(state) and not trabajo_nuevo_tras_sintesis(state):
        return _decision(
            "validation",
            "Hay una respuesta nueva sin validar: siempre se valida antes de terminar.",
            "Validá la respuesta actual.",
        ), "validar_antes_de_terminar"
    return None


def aplicar_guardrails(
    propuesta: SupervisorDecision, state: Mapping[str, Any], settings: Settings, conflictos: list[Conflicto]
) -> tuple[SupervisorDecision, list[str], Conflicto | None]:
    """Corrige la decisión del LLM si viola una regla. Devuelve (decisión, notas, conflicto atendido)."""
    destino: NextAgent = propuesta.next_agent
    instruccion = propuesta.instruction
    notas: list[str] = []
    atendido: Conflicto | None = None

    def cambiar(nuevo: NextAgent, motivo: str, nueva_instruccion: str | None = None) -> None:
        nonlocal destino, instruccion
        if nuevo != destino:
            notas.append(f"{destino} -> {nuevo}: {motivo}")
            destino = nuevo
            if nueva_instruccion is not None:
                instruccion = nueva_instruccion

    # 1. Conflictos pendientes: se resuelven primero (precedencia: el texto manda).
    for c in conflictos:
        if disponible(state, c.agente, settings):
            if destino != c.agente:
                cambiar(c.agente, f"conflicto pendiente ({c.descripcion})", c.instruccion)  # type: ignore[arg-type]
            elif c.instruccion not in instruccion:
                instruccion = f"{instruccion}\n{c.instruccion}".strip()
            atendido = c
            break

    # 2. Orden imposible (se vuelve a aplicar al final: una redirección posterior no puede saltearlo).
    v = state.get("validation")

    def corregir_orden() -> None:
        lid = licitacion_objetivo(state)
        if destino == "eligibility" and requisitos_vigentes(state, lid) is None:
            cambiar("requirements" if lid else "research", "no hay requisitos extraídos para evaluar")
        if destino == "requirements" and lid is None:
            cambiar("research", "no hay una licitación identificada (falta licitacion_id o un pliego en los hallazgos)")

    corregir_orden()
    if destino == "validation" and not state.get("final_answer"):
        cambiar("synthesizer", "no hay respuesta para validar")
    if destino == "validation" and respuesta_validada(state) and v is not None:
        siguiente: NextAgent = "synthesizer" if trabajo_nuevo_tras_sintesis(state) else (v.agent_to_refine or "finish")
        cambiar(siguiente, "validar dos veces la misma respuesta no cambia el resultado", v.feedback or instruccion)
    if destino == "finish":
        if not state.get("final_answer"):
            cambiar("synthesizer", "no se puede terminar sin respuesta")
        elif not respuesta_validada(state):
            cambiar("validation", "siempre se valida antes de terminar")
        elif v is not None and not v.passed and v.agent_to_refine and disponible(state, v.agent_to_refine, settings):
            cambiar(v.agent_to_refine, "la validación falló y quedan revisiones", v.feedback)

    # 3. Repetir una búsqueda que volvió vacía no cambia el resultado: se sigue con lo que hay.
    #    Solo vuelve si apareció algo nuevo que buscar: faltantes de requirements, o la validación lo pide.
    if destino == "research" and atendido is None and _busqueda_vacia_sin_novedades(state):
        cambiar(siguiente_en_cadena(state, settings), "research ya informó que no encontró la información")

    # 4. Límite de revisiones: ese agente no vuelve.
    if destino in SPECIALISTS and not disponible(state, destino, settings):
        cambiar(siguiente_en_cadena(state, settings), f"{destino} agotó sus {settings.max_revisions} revisiones")
    corregir_orden()
    if destino in SPECIALISTS and not disponible(state, destino, settings):
        cambiar(
            "synthesizer" if disponible(state, "synthesizer", settings) else "finish",
            f"{destino} agotó sus {settings.max_revisions} revisiones",
        )
    if destino == "validation" and respuesta_validada(state):  # puede venir de la regla 4
        cambiar("finish", "no quedan agentes para refinar")

    # 5. Corregir datos ya no sirve si el sintetizador no puede volver a redactar.
    if (
        destino in ("research", "requirements", "eligibility")
        and state.get("final_answer")
        and not disponible(state, "synthesizer", settings)
    ):
        cambiar("finish", "el sintetizador agotó sus revisiones: el cambio no llegaría a la respuesta")
    if destino == "finish" and not (respuesta_validada(state) and v is not None and v.passed):
        notas.append("ADVERTENCIA: se termina sin una validación aprobada.")
    if atendido is not None and destino != atendido.agente:
        atendido = None
    decision = SupervisorDecision(next_agent=destino, instruction=instruccion, reasoning=propuesta.reasoning)
    return decision, notas, atendido


# ---------------------------------------------------------------------------
# Nodo
# ---------------------------------------------------------------------------
def crear_nodo_supervisor(llm: Any, settings: Settings, pliegos: Mapping[str, PliegoMetadata]) -> Nodo:
    async def supervisor(state: dict[str, Any]) -> dict[str, Any]:
        t, paso = turno(state), state.get("step_count", 0) + 1
        t0 = agente_iniciado("supervisor")
        conflictos = detectar_conflictos(state, pliegos)
        atendido: Conflicto | None = None
        forzada = decision_forzada(state, paso, settings)
        salida: dict[str, Any] = {}
        if forzada:
            decision, regla = forzada
            notas = [f"decisión determinista ({regla})"]
            if decision.next_agent == "finish" and regla == "max_steps":
                notas.append("ADVERTENCIA: se termina por límite de pasos.")
                if not state.get("final_answer"):
                    salida["final_answer"] = "No pude completar el análisis dentro del límite de pasos."
        else:
            propuesta: SupervisorDecision = await structured(llm, SupervisorDecision, settings).ainvoke(
                [
                    SystemMessage(content=SYSTEM_PROMPT),
                    HumanMessage(content=f"ESTADO ACTUAL:\n{resumen_estado(state, settings)}"),
                ]
            )
            sin_trabajo = not any(c.agent in SPECIALISTS for c in contribuciones(state))
            if propuesta.fuera_de_alcance and sin_trabajo:
                # Termina rápido y sin gastar más: no hay nada que validar en una respuesta fija.
                decision = _decision("finish", propuesta.reasoning)
                notas = ["consulta fuera de alcance: se responde sin consultar a los especialistas"]
                salida |= {"final_answer": NO_INFO, "out_of_scope": True}
            else:
                if propuesta.fuera_de_alcance:
                    notas = ["el LLM marcó fuera_de_alcance con trabajo ya hecho: se ignora"]
                else:
                    notas = []
                decision, mas_notas, atendido = aplicar_guardrails(propuesta, state, settings, conflictos)
                notas += mas_notas

        destino = decision.next_agent
        datos: dict[str, Any] = {"next_agent": destino, "reasoning": decision.reasoning, "notas": notas}
        if atendido is not None:
            # El conflicto queda en contributions: así se audita y no se reintenta en bucle.
            datos |= {
                "conflicto": atendido.clave,
                "conflicto_descripcion": atendido.descripcion,
                "precedencia": PRECEDENCIA,
            }
            logger.warning("Conflicto detectado (%s): %s", atendido.clave, atendido.descripcion)
        if destino in SPECIALISTS and ya_actuo(state, destino):
            salida["revision_counts"] = {destino: 1}
        resumen = f"-> {destino}: {decision.reasoning}" + (f" [{'; '.join(notas)}]" if notas else "")
        agente_terminado("supervisor", t0, resumen)
        return salida | {
            "next_agent": destino,
            "current_instruction": decision.instruction,
            "step_count": paso,
            "contributions": [Contribution(agent="supervisor", turn=t, step=paso, summary=resumen, data=datos)],
            "messages": [AIMessage(content=f"[supervisor] {resumen}", name="supervisor")],
        }

    return supervisor
