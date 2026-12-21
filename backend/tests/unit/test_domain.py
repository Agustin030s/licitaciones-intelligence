"""Validadores Pydantic del dominio: perfil de empresa, requisitos, elegibilidad y runs."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from pydantic import ValidationError

from backend.domain.company import PerfilEmpresa, cuit_valido, load_company_profile
from backend.domain.licitacion import (
    CampoFaltante,
    Cita,
    EstadoRequisito,
    EvaluacionRequisito,
    InformeElegibilidad,
    Recomendacion,
    RequisitosLicitacion,
    extraer_citas,
)
from backend.domain.runs import (
    ALLOWED_TRANSITIONS,
    TERMINAL_STATUSES,
    AgentStarted,
    RunCompleted,
    RunStatus,
    TokenDelta,
    can_transition,
    parse_event,
)
from backend.tests.conftest import COMPANY_PROFILE


# --- Perfil de la empresa ----------------------------------------------------------
@pytest.fixture
def perfil_dict() -> dict[str, Any]:
    return json.loads(COMPANY_PROFILE.read_text(encoding="utf-8"))  # type: ignore[no-any-return]


def test_el_perfil_versionado_es_valido() -> None:
    perfil = load_company_profile(COMPANY_PROFILE)
    assert perfil.ficticia is True
    assert perfil.capacidad_financiera.liquidez_corriente == Decimal("2.00")
    assert perfil.opera_en("cordoba") and perfil.opera_en("Córdoba") and not perfil.opera_en("Salta")
    assert perfil.facturacion_promedio(3) == Decimal("2516666666.67")


def test_certificaciones_vigentes_segun_fecha() -> None:
    perfil = load_company_profile(COMPANY_PROFILE)
    nombres = {c.nombre for c in perfil.certificaciones_vigentes(date(2026, 12, 19))}
    assert "ISO 9001:2015" in nombres and "CMMI-DEV Nivel 3" not in nombres


@pytest.mark.parametrize(("cuit", "valido"), [("30-71234567-1", True), ("30-71234567-2", False), ("20-1", False)])
def test_cuit(cuit: str, valido: bool) -> None:
    assert cuit_valido(cuit) is valido


@pytest.mark.parametrize(
    ("cambio", "error"),
    [
        (lambda p: p.update(cuit="30-71234567-9"), "dígito verificador"),
        (lambda p: p.update(provincias=["Mendoza", "Atlántida"]), "Provincias desconocidas"),
        (lambda p: p["facturacion_anual"].append({"anio": 2025, "monto_ars": "1.00"}), "años repetidos"),
        (lambda p: p["experiencia"][0].update(anio=2999), "futuro"),
        (lambda p: p["experiencia"][0].update(monto_ars="-5"), "greater than 0"),
        (lambda p: p.update(campo_inventado=1), "Extra inputs"),
    ],
)
def test_perfil_invalido(perfil_dict: dict[str, Any], cambio: Any, error: str) -> None:
    cambio(perfil_dict)
    with pytest.raises(ValidationError, match=error):
        PerfilEmpresa.model_validate(perfil_dict)


# --- Requisitos y citas ------------------------------------------------------------
def test_requisitos_con_campos_faltantes_y_motivo() -> None:
    req = RequisitosLicitacion(
        licitacion_id="pliego-anses-2026-001",
        garantia_oferta_pct=5,
        campos_faltantes=[CampoFaltante(campo="monto_estimado_ars", motivo="El pliego no publica el presupuesto.")],
    )
    assert req.monto_estimado_ars is None
    assert req.campos_faltantes[0].motivo


def test_campo_informado_no_puede_figurar_como_faltante() -> None:
    with pytest.raises(ValidationError, match="campos_faltantes"):
        RequisitosLicitacion(
            licitacion_id="pliego-x",
            monto_estimado_ars=1000,
            campos_faltantes=[CampoFaltante(campo="monto_estimado_ars", motivo="?")],
        )


@pytest.mark.parametrize("pct", [0.05, 150])
def test_porcentaje_de_garantia_fuera_de_rango(pct: float) -> None:
    with pytest.raises(ValidationError, match="porcentaje"):
        RequisitosLicitacion(licitacion_id="pliego-x", garantia_oferta_pct=pct)


def test_cita_formato_y_extraccion() -> None:
    cita = Cita(doc_id="decreto-1030-2016", page=12, texto="ARTÍCULO 78")
    assert cita.etiqueta == "[decreto-1030-2016 p.12]"
    assert extraer_citas(f"Según {cita.etiqueta} y [pliego-x p.3].") == [("decreto-1030-2016", 12), ("pliego-x", 3)]
    with pytest.raises(ValidationError):
        Cita(doc_id="Con Espacios", page=1, texto="x")
    with pytest.raises(ValidationError):
        Cita(doc_id="pliego-x", page=0, texto="x")


def test_schema_extraible_por_llm_sin_restricciones_numericas() -> None:
    """La salida estructurada de Claude no admite minimum/maximum en el JSON Schema."""
    schema = json.dumps(RequisitosLicitacion.model_json_schema())
    assert "minimum" not in schema and "maximum" not in schema


# --- Elegibilidad --------------------------------------------------------------------
def _evaluacion(estado: EstadoRequisito, excluyente: bool = True, brecha: str | None = None) -> EvaluacionRequisito:
    return EvaluacionRequisito(
        requisito="Experiencia en mesa de ayuda",
        categoria="experiencia",
        excluyente=excluyente,
        estado=estado,
        evidencia="2 antecedentes",
        brecha=brecha,
    )


def test_no_cumple_exige_brecha() -> None:
    with pytest.raises(ValidationError, match="brecha"):
        _evaluacion(EstadoRequisito.NO_CUMPLE)


def test_no_se_recomienda_presentarse_con_un_excluyente_incumplido() -> None:
    with pytest.raises(ValidationError, match="excluyente"):
        InformeElegibilidad(
            licitacion_id="pliego-x",
            recomendacion=Recomendacion.PRESENTARSE,
            puntaje=80,
            evaluaciones=[_evaluacion(EstadoRequisito.NO_CUMPLE, brecha="Falta 1 antecedente")],
        )
    informe = InformeElegibilidad(
        licitacion_id="pliego-x",
        recomendacion=Recomendacion.NO_PRESENTARSE,
        puntaje=30,
        evaluaciones=[_evaluacion(EstadoRequisito.NO_CUMPLE, brecha="Falta 1 antecedente")],
    )
    assert informe.recomendacion is Recomendacion.NO_PRESENTARSE


# --- Runs ------------------------------------------------------------------------------
def test_maquina_de_estados() -> None:
    assert can_transition(RunStatus.PENDING, RunStatus.RUNNING)
    assert can_transition(RunStatus.RUNNING, RunStatus.AWAITING_APPROVAL)
    assert can_transition(RunStatus.AWAITING_APPROVAL, RunStatus.PENDING)
    assert not can_transition(RunStatus.PENDING, RunStatus.DONE)
    assert not can_transition(RunStatus.AWAITING_APPROVAL, RunStatus.DONE)
    for terminal in TERMINAL_STATUSES:
        assert terminal.is_terminal and ALLOWED_TRANSITIONS[terminal] == frozenset()
    assert set(ALLOWED_TRANSITIONS) == set(RunStatus)


def test_eventos_ida_y_vuelta_por_json() -> None:
    for evento in (
        AgentStarted(run_id="r1", agent="research_agent"),
        TokenDelta(run_id="r1", text="Hola"),
        RunCompleted(run_id="r1", status=RunStatus.DONE, final_answer="ok"),
    ):
        recuperado = parse_event(evento.model_dump_json())
        assert type(recuperado) is type(evento) and recuperado == evento


def test_evento_de_tipo_desconocido_se_rechaza() -> None:
    with pytest.raises(ValidationError):
        parse_event({"type": "run.exploded", "run_id": "r1"})
