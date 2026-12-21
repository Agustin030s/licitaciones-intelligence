"""Estado compartido, contexto mínimo por agente, números escritos y grounding de citas."""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from backend.agents.base import EjecucionReAct, Observacion, cita_verificada, normalizar_texto, paginas_observadas
from backend.agents.numbers import fecha_presente, interpretaciones, numero_presente, numeros_en
from backend.agents.state import (
    Contribution,
    Finding,
    SourceRef,
    ValidationReport,
    calculos_de,
    context_for,
    initial_input,
    licitacion_objetivo,
    merge_counts,
    ultima_contribucion,
)
from backend.domain.licitacion import Calculo
from backend.tests.agent_fakes import LID, requisitos
from backend.tools.search_tools import Fragmento, PaginaLeida, ResultadoBusqueda


def estado(**campos: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "task": "¿Nos conviene presentarnos?",
        "turn": 1,
        "step_count": 0,
        "contributions": [],
        "findings": [],
        "sources": [],
        "requirements": [],
        "eligibility": [],
        "calculations": [],
    }
    return base | campos


def hallazgo(doc_id: str = "compendio-test", page: int = 80, doc_type: str = "normativa", turn: int = 1) -> Finding:
    return Finding(claim="c", quote="q", doc_id=doc_id, page=page, doc_type=doc_type, turn=turn)


# --- reducers y entrada ----------------------------------------------------------
def test_merge_counts_suma_y_reinicia() -> None:
    assert merge_counts({"research": 1}, {"research": 1, "eligibility": 1}) == {"research": 2, "eligibility": 1}
    assert merge_counts(None, {"research": 1}) == {"research": 1}
    assert merge_counts({"research": 3}, None) == {}


def test_initial_input_conserva_la_licitacion_si_no_se_indica() -> None:
    assert initial_input("hola", LID)["licitacion_id"] == LID
    assert "licitacion_id" not in initial_input("¿y la garantía?")


# --- lectura del estado -----------------------------------------------------------
def test_licitacion_objetivo() -> None:
    assert licitacion_objetivo(estado(licitacion_id=LID)) == LID
    assert licitacion_objetivo(estado(findings=[hallazgo(LID, 3, "pliego")])) == LID
    dos = [hallazgo(LID, 3, "pliego"), hallazgo("pliego-otro-2026", 1, "pliego")]
    assert licitacion_objetivo(estado(findings=dos)) is None  # con varios pliegos no se adivina
    assert licitacion_objetivo(estado(findings=[hallazgo(LID, 3, "pliego", turn=0)])) is None  # otro turno


def test_contribuciones_del_turno_actual() -> None:
    vieja = Contribution(agent="research", turn=0, step=1, summary="turno anterior")
    assert ultima_contribucion(estado(contributions=[vieja]), "research") is None
    nueva = vieja.model_copy(update={"turn": 1})
    assert ultima_contribucion(estado(contributions=[vieja, nueva]), "research") is nueva


def test_calculos_de_la_ultima_corrida() -> None:
    viejo = Calculo(nombre="garantia_oferta_ars", valor=1, unidad="ARS", formula="f", licitacion_id=LID)
    nuevo = viejo.model_copy(update={"valor": 2})
    otro = viejo.model_copy(update={"licitacion_id": "pliego-otro-2026"})
    assert [c.valor for c in calculos_de(estado(calculations=[viejo, nuevo, otro]), LID)] == [2]


# --- contexto mínimo ----------------------------------------------------------------
def test_contexto_minimo_no_incluye_el_historial() -> None:
    s = estado(
        licitacion_id=LID,
        current_instruction="Buscá la garantía",
        messages=["mensaje crudo de otro agente"],
        findings=[hallazgo()],
        requirements=[requisitos(campos_faltantes=[])],
    )
    research = context_for(s, "research")
    assert "Buscá la garantía" in research and f"LICITACIÓN EN ANÁLISIS: {LID}" in research
    assert "mensaje crudo" not in research
    assert "[compendio-test p.80]" in research  # para no repetir búsquedas

    eligibility = context_for(s, "eligibility")
    assert '"garantia_oferta_pct":5.0' in eligibility and "HALLAZGOS" not in eligibility

    sintesis = context_for(s | {"sources": [SourceRef(doc_id=LID, page=3)]}, "synthesizer")
    for parte in (
        "HALLAZGOS",
        "REQUISITOS",
        "CITAS DE LOS REQUISITOS",
        "INFORME DE ELEGIBILIDAD",
        "CÁLCULOS",
        f"[{LID} p.3]",
    ):
        assert parte in sintesis


def test_contexto_incluye_las_correcciones_solo_para_el_agente_indicado() -> None:
    rechazo = ValidationReport(
        passed=False, turn=1, issues=["cita inventada"], agent_to_refine="synthesizer", feedback="Corregí las citas."
    )
    s = estado(validation=rechazo)
    assert "Corregí las citas." in context_for(s, "synthesizer")
    assert "Corregí las citas." not in context_for(s, "research")
    assert "Corregí las citas." not in context_for(s | {"turn": 2}, "synthesizer")  # reporte de otro turno


def test_contexto_de_research_pide_los_campos_faltantes() -> None:
    req = requisitos(
        monto_estimado_ars=None, campos_faltantes=[{"campo": "monto_estimado_ars", "motivo": "remite a un anexo"}]
    )
    texto = context_for(estado(licitacion_id=LID, requirements=[req]), "research")
    assert "monto_estimado_ars: remite a un anexo" in texto


# --- números --------------------------------------------------------------------
@pytest.mark.parametrize(
    ("token", "esperado"),
    [
        ("1.234.567,89", {1234567.89}),
        ("1,234,567.89", {1234567.89}),
        ("2,5", {2.5}),
        ("1.200", {1200.0, 1.2}),  # ambiguo: se aceptan las dos lecturas
        ("-3", {-3.0}),
        ("120.000.000", {120000000.0}),
    ],
)
def test_interpretaciones(token: str, esperado: set[float]) -> None:
    assert interpretaciones(token) == esperado


def test_millones_y_presencia() -> None:
    [(_, lecturas)] = numeros_en("factura 3.720 millones")
    assert 3_720_000_000 in lecturas
    assert numero_presente(5, "del cinco por ciento (5%)")
    assert numero_presente(120_000_000, "asciende a $ 120.000.000,00")
    assert not numero_presente(7, "del cinco por ciento (5%)")


def test_fecha_presente_en_varios_formatos() -> None:
    f = date(2027, 3, 5)
    for texto in ("apertura: 05/03/2027", "apertura 5-3-2027", "el 5 de marzo de 2027", "2027-03-05"):
        assert fecha_presente(f, texto), texto
    assert not fecha_presente(f, "el 15/03/2027")


# --- grounding --------------------------------------------------------------------
def test_normalizar_une_palabras_cortadas_por_el_pdf() -> None:
    assert normalizar_texto("la contrata-\nción «directa»") == "la contratacion directa"


def test_cita_verificada() -> None:
    pagina = normalizar_texto("El oferente deberá constituir una garantía equivalente al cinco por ciento (5%).")
    assert cita_verificada("deberá constituir una garantía", pagina)
    assert cita_verificada("El oferente deberá ... cinco por ciento (5%)", pagina)  # elipsis
    assert not cita_verificada("deberá constituir una fianza", pagina)
    assert not cita_verificada("garantía", pagina)  # tramo demasiado corto: no vale una palabra suelta
    assert not cita_verificada("deberá constituir una garantía", None)


def test_paginas_observadas_junta_fragmentos_y_lecturas() -> None:
    busqueda = ResultadoBusqueda(
        fragmentos=[Fragmento(doc_id=LID, page=3, etiqueta="", texto="Texto del fragmento", score=1)]
    )
    lectura = PaginaLeida(doc_id=LID, page=6, etiqueta="", texto="Texto de la página")
    fallida = PaginaLeida(ok=False, error="no existe", doc_id=LID, page=9)
    ejecucion = EjecucionReAct(
        observaciones=[
            Observacion("a", {}, busqueda, True),
            Observacion("b", {}, lectura, True),
            Observacion("c", {}, fallida, False),
        ]
    )
    assert paginas_observadas(ejecucion) == {(LID, 3): "texto del fragmento", (LID, 6): "texto de la pagina"}


def test_porcentajes_y_dias_exigen_su_unidad() -> None:
    texto = normalizar_texto(
        "La apertura es el 15/03/2027. Garantía del cinco por ciento (5%). Plazo: sesenta (60) días."
    )
    assert numero_presente(5, texto, unidad="%|por ciento")
    assert not numero_presente(3, texto, unidad="%|por ciento")  # el "03" de la fecha no cuenta
    assert numero_presente(3, texto)  # sin unidad, sí
    assert numero_presente(60, texto, unidad="d[ií]as")
    assert not numero_presente(15, texto, unidad="d[ií]as")
