"""Supervisor: paradas duras, guardrails, conflictos y fuera de alcance (LLM simulado)."""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from backend.agents.state import Contribution, Finding, SupervisorDecision, ValidationReport
from backend.agents.supervisor import (
    NO_INFO,
    aplicar_guardrails,
    crear_nodo_supervisor,
    decision_forzada,
    detectar_conflictos,
    resumen_estado,
    siguiente_en_cadena,
)
from backend.agents.validation import answer_id
from backend.core.config import Settings
from backend.domain.licitacion import EstadoRequisito, EvaluacionRequisito, InformeElegibilidad, Recomendacion
from backend.rag.models import PliegoMetadata
from backend.tests.agent_fakes import LID, requisitos, supervisor_guionado


def c(agent: str, turn: int = 1, **data: Any) -> Contribution:
    return Contribution(agent=agent, turn=turn, step=1, summary=agent, data=data)


def estado(**campos: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "task": "¿Nos conviene presentarnos?",
        "turn": 1,
        "step_count": 2,
        "contributions": [],
        "findings": [],
        "requirements": [],
        "eligibility": [],
        "calculations": [],
        "revision_counts": {},
        "licitacion_id": LID,
    }
    return base | campos


def con_respuesta(
    validada: bool | None, texto: str = "Respuesta", agente: str | None = None, **campos: Any
) -> dict[str, Any]:
    s = estado(final_answer=texto, contributions=[c("research"), c("synthesizer")], **campos)
    if validada is not None:
        s["validation"] = ValidationReport(
            passed=validada,
            turn=1,
            answer_id=answer_id(texto),
            agent_to_refine=None if validada else agente or "synthesizer",
            feedback="corregir",
        )
    return s


def propuesta(destino: str) -> SupervisorDecision:
    return SupervisorDecision(next_agent=destino, instruction="hacé X", reasoning="r")  # type: ignore[arg-type]


def informe(rec: Recomendacion = Recomendacion.PRESENTARSE) -> InformeElegibilidad:
    ev = EvaluacionRequisito(requisito="r", categoria="tecnico", estado=EstadoRequisito.CUMPLE, evidencia="e")
    return InformeElegibilidad(licitacion_id=LID, recomendacion=rec, puntaje=100, evaluaciones=[ev])


# --- paradas duras ----------------------------------------------------------------
def test_validacion_aprobada_termina(settings: Settings) -> None:
    decision, regla = decision_forzada(con_respuesta(True), 3, settings)  # type: ignore[misc]
    assert (decision.next_agent, regla) == ("finish", "validacion_aprobada")


def test_respuesta_sin_validar_va_a_validacion(settings: Settings) -> None:
    decision, regla = decision_forzada(con_respuesta(None), 3, settings)  # type: ignore[misc]
    assert (decision.next_agent, regla) == ("validation", "validar_antes_de_terminar")


def test_validacion_de_otro_turno_no_cuenta(settings: Settings) -> None:
    s = con_respuesta(True)
    s["validation"] = s["validation"].model_copy(update={"turn": 0})
    assert decision_forzada(s, 3, settings)[0].next_agent == "validation"  # type: ignore[index]


def test_limite_de_pasos(make_settings: Any) -> None:
    s = make_settings(max_steps=5)
    sin_respuesta = estado(contributions=[c("research")])
    assert decision_forzada(sin_respuesta, 5, s)[0].next_agent == "synthesizer"  # type: ignore[index]
    assert decision_forzada(sin_respuesta, 6, s)[0].next_agent == "finish"  # type: ignore[index]
    assert decision_forzada(estado(), 2, s) is None


# --- guardrails -------------------------------------------------------------------
def test_elegibilidad_sin_requisitos_va_a_requisitos(settings: Settings) -> None:
    decision, notas, _ = aplicar_guardrails(propuesta("eligibility"), estado(), settings, [])
    assert decision.next_agent == "requirements" and "no hay requisitos" in notas[0]


def test_requisitos_sin_licitacion_va_a_research(settings: Settings) -> None:
    decision, _, _ = aplicar_guardrails(propuesta("requirements"), estado(licitacion_id=None), settings, [])
    assert decision.next_agent == "research"


def test_no_se_termina_sin_respuesta_ni_validacion(settings: Settings) -> None:
    assert aplicar_guardrails(propuesta("finish"), estado(), settings, [])[0].next_agent == "synthesizer"
    assert aplicar_guardrails(propuesta("finish"), con_respuesta(None), settings, [])[0].next_agent == "validation"
    assert aplicar_guardrails(propuesta("validation"), estado(), settings, [])[0].next_agent == "synthesizer"


def test_validacion_fallida_vuelve_al_agente_indicado(settings: Settings) -> None:
    s = con_respuesta(False, agente="eligibility", requirements=[requisitos()])
    decision, _, _ = aplicar_guardrails(propuesta("finish"), s, settings, [])
    assert (decision.next_agent, decision.instruction) == ("eligibility", "corregir")
    # Validar de nuevo la MISMA respuesta no cambia nada: se va a refinar.
    assert aplicar_guardrails(propuesta("validation"), s, settings, [])[0].next_agent == "eligibility"


def test_limite_de_revisiones(settings: Settings) -> None:
    s = con_respuesta(False, revision_counts={"synthesizer": settings.max_revisions})
    decision, notas, _ = aplicar_guardrails(propuesta("synthesizer"), s, settings, [])
    assert decision.next_agent == "finish"
    assert any("agotó" in n for n in notas) and any("ADVERTENCIA" in n for n in notas)
    # Corregir datos no sirve si el sintetizador ya no puede reescribir.
    assert aplicar_guardrails(propuesta("research"), s, settings, [])[0].next_agent == "finish"


def test_no_se_repite_una_busqueda_vacia(settings: Settings) -> None:
    s = estado(contributions=[c("research", sin_resultados=True)])
    assert aplicar_guardrails(propuesta("research"), s, settings, [])[0].next_agent == "synthesizer"
    assert siguiente_en_cadena(s, settings) == "synthesizer"


# --- conflictos -------------------------------------------------------------------
def _meta(**campos: Any) -> dict[str, PliegoMetadata]:
    base = {
        "id": LID,
        "organismo": "Org",
        "numero_proceso": "99-0001-LPU26",
        "archivo": f"{LID}.pdf",
        "fecha_descarga": date(2026, 12, 1),
    }
    return {LID: PliegoMetadata.model_validate(base | campos)}


def test_conflicto_requisitos_vs_comprar_manda_el_texto(settings: Settings) -> None:
    s = estado(requirements=[requisitos()], contributions=[c("requirements", licitacion_id=LID)])
    [conflicto] = detectar_conflictos(s, _meta(garantia_oferta_pct=3))
    assert conflicto.agente == "requirements" and "manda el texto" in conflicto.instruccion
    assert detectar_conflictos(s, _meta(garantia_oferta_pct=5)) == []

    decision, _, atendido = aplicar_guardrails(propuesta("synthesizer"), s, settings, [conflicto])
    assert decision.next_agent == "requirements" and atendido == conflicto
    # Registrado en contributions: no se vuelve a reclamar en este turno.
    s["contributions"].append(c("supervisor", conflicto=conflicto.clave))
    assert detectar_conflictos(s, _meta(garantia_oferta_pct=3)) == []


def test_elegibilidad_desactualizada_se_recalcula() -> None:
    contribs = [
        c("requirements", licitacion_id=LID),
        c("eligibility", licitacion_id=LID),
        c("requirements", licitacion_id=LID),
    ]
    s = estado(requirements=[requisitos()], eligibility=[informe()], contributions=contribs)
    [conflicto] = detectar_conflictos(s, {})
    assert conflicto.agente == "eligibility"
    al_dia = estado(requirements=[requisitos()], eligibility=[informe()], contributions=contribs[:2])
    assert detectar_conflictos(al_dia, {}) == []


def test_resumen_estado_es_json_compacto(settings: Settings) -> None:
    s = estado(
        requirements=[requisitos()],
        eligibility=[informe()],
        findings=[Finding(claim="Garantía del 5 %", quote="q", doc_id=LID, page=3, doc_type="pliego", turn=1)],
    )
    resumen = resumen_estado(s, settings)
    assert '"recomendacion": "PRESENTARSE"' in resumen and f"[{LID} p.3] Garantía del 5 %" in resumen
    assert "messages" not in resumen


# --- nodo ---------------------------------------------------------------------------
async def test_nodo_rutea_y_cuenta_revisiones(settings: Settings) -> None:
    nodo = crear_nodo_supervisor(supervisor_guionado(["research"]), settings, {})
    salida = await nodo(estado(contributions=[c("research")]))
    assert salida["next_agent"] == "research" and salida["step_count"] == 3
    assert salida["revision_counts"] == {"research": 1}  # ya había actuado: es una revisión
    assert salida["contributions"][0].agent == "supervisor"


async def test_fuera_de_alcance_termina_rapido(settings: Settings) -> None:
    llm = supervisor_guionado(["finish"], fuera_de_alcance=True)
    salida = await crear_nodo_supervisor(llm, settings, {})(estado(task="¿Qué tiempo hace en Mendoza?", step_count=0))
    assert salida["next_agent"] == "finish" and salida["out_of_scope"] is True
    assert salida["final_answer"] == NO_INFO and llm.llamadas_estructuradas == 1


async def test_fuera_de_alcance_se_ignora_si_ya_hubo_trabajo(settings: Settings) -> None:
    llm = supervisor_guionado(["synthesizer"], fuera_de_alcance=True)
    salida = await crear_nodo_supervisor(llm, settings, {})(estado(contributions=[c("research")]))
    assert salida["next_agent"] == "synthesizer" and "out_of_scope" not in salida


async def test_decision_forzada_no_llama_al_llm(settings: Settings) -> None:
    llm = supervisor_guionado(["research"])
    salida = await crear_nodo_supervisor(llm, settings, {})(con_respuesta(True))
    assert salida["next_agent"] == "finish" and llm.llamadas_estructuradas == 0


async def test_limite_de_pasos_sin_respuesta_deja_un_mensaje(make_settings: Any) -> None:
    s = make_settings(max_steps=2)
    salida = await crear_nodo_supervisor(supervisor_guionado(["research"]), s, {})(
        estado(step_count=2, contributions=[c("research"), c("synthesizer")], revision_counts={"synthesizer": 2})
    )
    assert salida["next_agent"] == "finish" and "límite de pasos" in salida["final_answer"]


@pytest.mark.parametrize("destino", ["research", "requirements", "eligibility", "synthesizer"])
async def test_conflicto_registrado_en_contributions(settings: Settings, destino: str) -> None:
    s = estado(requirements=[requisitos()], contributions=[c("requirements", licitacion_id=LID)])
    salida = await crear_nodo_supervisor(supervisor_guionado([destino]), settings, _meta(garantia_oferta_pct=3))(s)
    datos = salida["contributions"][0].data
    assert salida["next_agent"] == "requirements"
    assert datos["conflicto"].startswith("garantia_oferta_pct:") and "texto del documento" in datos["precedencia"]
