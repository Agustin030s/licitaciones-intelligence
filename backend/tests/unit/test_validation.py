"""Validación: reglas en código (citas, cifras, contradicciones) y juez LLM simulado."""

from __future__ import annotations

from typing import Any

from backend.agents.state import Finding, SourceRef
from backend.agents.validation import JuicioLLM, crear_nodo_validation, reglas_deterministas, umbrales
from backend.core.config import Settings
from backend.domain.licitacion import Calculo, EstadoRequisito, EvaluacionRequisito, InformeElegibilidad, Recomendacion
from backend.tests.agent_fakes import CITA_NORMA, LID, NORMA_DOC, RESPUESTA_OK, FakeLLM, requisitos
from backend.tools.eligibility_tools import calcular_garantia


def _informe(rec: Recomendacion = Recomendacion.PRESENTARSE) -> InformeElegibilidad:
    ev = EvaluacionRequisito(
        requisito="Antecedentes",
        categoria="experiencia",
        estado=EstadoRequisito.CUMPLE,
        evidencia="2 antecedente(s) cumplen; se exigen 2.",
    )
    return InformeElegibilidad(licitacion_id=LID, recomendacion=rec, puntaje=100, evaluaciones=[ev])


def _calculos() -> list[Calculo]:
    dias = Calculo(nombre="dias_hasta_apertura", valor=42, unidad="días corridos", formula="f", licitacion_id=LID)
    return [
        calcular_garantia(120_000_000, 5, concepto="oferta", licitacion_id=LID),
        calcular_garantia(120_000_000, 10, concepto="cumplimiento", licitacion_id=LID),
        dias,
    ]


def estado(respuesta: str = RESPUESTA_OK, **campos: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "task": "¿Nos conviene presentarnos?",
        "turn": 1,
        "step_count": 5,
        "licitacion_id": LID,
        "final_answer": respuesta,
        "sources": [SourceRef(doc_id=LID, page=p) for p in (3, 5, 6)] + [SourceRef(doc_id=NORMA_DOC, page=80)],
        "findings": [Finding(claim="Garantía 5 %", quote=CITA_NORMA, doc_id=NORMA_DOC, page=80, turn=1)],
        "requirements": [requisitos()],
        "eligibility": [_informe()],
        "calculations": _calculos(),
        "contributions": [],
    }
    return base | campos


def juez(**notas: Any) -> FakeLLM:
    def estructurado(schema: Any, entrada: Any) -> JuicioLLM:
        base = {
            "completitud": 5,
            "grounding": 5,
            "claridad": 5,
            "issues": [],
            "agent_to_refine": "ninguno",
            "feedback": "",
        }
        return JuicioLLM(**(base | notas))

    return FakeLLM(estructurado=estructurado)


# --- reglas ---------------------------------------------------------------------
def test_respuesta_correcta_pasa_las_reglas() -> None:
    assert reglas_deterministas(estado()) == []


def test_respuesta_vacia() -> None:
    assert reglas_deterministas(estado("  ")) == [("synthesizer", "La respuesta final está vacía.")]


def test_cita_a_pagina_no_recuperada() -> None:
    problemas = reglas_deterministas(estado(RESPUESTA_OK + f" Ver [{LID} p.9]."))
    assert problemas == [("synthesizer", f"Citas a páginas que ninguna herramienta devolvió: [{LID} p.9].")]


def test_cita_con_formato_invalido_y_respuesta_sin_citas() -> None:
    problemas = [p for _, p in reglas_deterministas(estado("Recomendación: PRESENTARSE [pliego p. 3]."))]
    assert any("formato inválido" in p for p in problemas)
    assert any("no cita ninguna fuente" in p for p in problemas)


def test_cifra_sin_respaldo() -> None:
    problemas = reglas_deterministas(estado(RESPUESTA_OK + " El costo total ronda los $ 7.345.000."))
    assert problemas == [
        (
            "synthesizer",
            "Cifras sin respaldo en cálculos, requisitos ni citas: 7.345.000. Usá solo valores calculados o citados.",
        )
    ]


def test_referencias_normativas_fechas_y_enteros_chicos_no_son_cifras() -> None:
    extra = (
        " Según el artículo 78 del Decreto 1023/2001 y el expediente EX-2026-123-APN, la apertura del "
        "15/03/2027 (proceso 99-0001-LPU26) exige 3 copias. 1) Presentar oferta."
    )
    assert reglas_deterministas(estado(RESPUESTA_OK + extra)) == []


def test_recomendacion_contradictoria() -> None:
    texto = RESPUESTA_OK.replace("PRESENTARSE (", "NO_PRESENTARSE (")
    assert reglas_deterministas(estado(texto)) == [
        ("synthesizer", "La respuesta recomienda NO_PRESENTARSE pero el informe dice PRESENTARSE.")
    ]
    assert reglas_deterministas(estado(eligibility=[]))[0] == (
        "eligibility",
        "La respuesta da una recomendación pero no hay informe de elegibilidad.",
    )
    sin_requisitos = reglas_deterministas(estado(eligibility=[], requirements=[]))
    assert (
        "synthesizer",
        "La respuesta da una recomendación sin informe de elegibilidad: no recomiendes sin evaluar.",
    ) in sin_requisitos


def test_calculo_con_porcentaje_distinto_al_pliego() -> None:
    mal = calcular_garantia(120_000_000, 3, concepto="oferta", licitacion_id=LID)
    problemas = reglas_deterministas(
        estado(RESPUESTA_OK.replace("6.000.000,00", "3.600.000,00"), calculations=[*_calculos(), mal])
    )
    assert problemas == [
        (
            "eligibility",
            "garantia_oferta_ars se calculó con 3.0 % pero el pliego dice 5.0 %: "
            "recalcular (el texto del documento manda).",
        )
    ]


# --- juez -----------------------------------------------------------------------
def test_umbrales_grounding_mas_exigente(make_settings: Any) -> None:
    assert umbrales(make_settings(min_judge_score=3, min_grounding_score=4)) == {
        "completitud": 3,
        "grounding": 4,
        "claridad": 3,
    }


async def test_nodo_aprueba_con_reglas_y_juez(settings: Settings) -> None:
    salida = await crear_nodo_validation(juez(), settings)(estado())
    reporte = salida["validation"]
    assert reporte.passed and reporte.scores == {"completitud": 5, "grounding": 5, "claridad": 5}
    assert reporte.agent_to_refine is None and reporte.turn == 1 and reporte.answer_id


async def test_reglas_fallidas_no_gastan_juez(settings: Settings) -> None:
    llm = juez()
    salida = await crear_nodo_validation(llm, settings)(estado(RESPUESTA_OK + f" [{LID} p.9]"))
    assert not salida["validation"].passed and llm.llamadas_estructuradas == 0


async def test_juez_bajo_umbral_indica_quien_refina(settings: Settings) -> None:
    llm = juez(
        grounding=3, issues=["El plazo de 42 días no figura"], agent_to_refine="eligibility", feedback="Recalculá."
    )
    reporte = (await crear_nodo_validation(llm, settings)(estado()))["validation"]
    assert not reporte.passed and reporte.agent_to_refine == "eligibility"
    assert reporte.issues[0] == "Juez: grounding 3 < 4." and "Recalculá." in reporte.feedback


async def test_prioridad_de_refinamiento_va_de_los_datos_a_la_redaccion(settings: Settings) -> None:
    texto = RESPUESTA_OK + " [pliego-test-2026-001 p.9]"  # problema del sintetizador
    mal = calcular_garantia(120_000_000, 3, concepto="oferta", licitacion_id=LID)  # problema de elegibilidad
    reporte = (await crear_nodo_validation(juez(), settings)(estado(texto, calculations=[*_calculos(), mal])))[
        "validation"
    ]
    assert reporte.agent_to_refine == "eligibility" and len(reporte.issues) == 3


async def test_si_el_juez_falla_deciden_las_reglas(settings: Settings) -> None:
    def roto(schema: Any, entrada: Any) -> Any:
        raise TimeoutError("sin respuesta")

    reporte = (await crear_nodo_validation(FakeLLM(estructurado=roto), settings)(estado()))["validation"]
    assert reporte.passed and reporte.scores == {}
