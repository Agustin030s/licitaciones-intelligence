"""ADR 0010: datos del portal COMPR.AR como fuente citable y fecha de referencia del análisis."""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from backend.agents.base import Observacion
from backend.agents.eligibility_agent import argumentos_validos, crear_nodo_eligibility
from backend.agents.requirements_agent import aplicar_portal, valores_portal
from backend.agents.state import context_for, fecha_referencia, initial_input
from backend.agents.validation import fechas_en, reglas_portal
from backend.core.config import Settings
from backend.domain.licitacion import CampoFaltante, DatoPortal, Plazos, extraer_citas_portal
from backend.rag.models import PliegoMetadata
from backend.tests.agent_fakes import HOY, LID, FakeLLM, perfil, requisitos
from backend.tests.unit.test_agents_nodes import estado

PROCESO = "81-0014-LPU25"
ETIQUETA = f"[COMPR.AR {PROCESO} (metadata.csv)]"


def meta(**cambios: Any) -> PliegoMetadata:
    base: dict[str, Any] = {
        "id": LID,
        "numero_proceso": PROCESO,
        "fecha_apertura": date(2027, 3, 15),
        "monto_adjudicado": "463663220.69",
    }
    return PliegoMetadata(**(base | cambios))


def sin_apertura() -> Any:
    return requisitos(
        plazos=Plazos(mantenimiento_oferta_dias=60),
        campos_faltantes=[CampoFaltante(campo="plazos.fecha_apertura", motivo="no figura en el pliego")],
    )


# --- aplicar_portal: precedencia pliego > portal ------------------------------------------
def test_el_portal_completa_la_apertura_que_falta() -> None:
    req, conflictos, notas = aplicar_portal(sin_apertura(), meta())
    assert req.plazos.fecha_apertura == date(2027, 3, 15) and conflictos == []
    assert req.campos_faltantes == [] and "portal COMPR.AR" in notas[0]
    fecha = next(d for d in req.datos_portal if d.campo == "fecha_apertura")
    assert fecha.valor == "2027-03-15" and fecha.etiqueta == ETIQUETA


def test_si_no_coinciden_manda_el_pliego_y_queda_el_conflicto() -> None:
    req, conflictos, _ = aplicar_portal(requisitos(), meta(fecha_apertura=date(2027, 3, 20)))
    assert req.plazos.fecha_apertura == date(2027, 3, 15)  # la del pliego
    assert "manda el pliego" in conflictos[0] and "2027-03-20" in conflictos[0]
    assert not any(d.campo == "fecha_apertura" for d in req.datos_portal)


def test_el_monto_adjudicado_nunca_es_el_estimado() -> None:
    req, _, _ = aplicar_portal(requisitos(monto_estimado_ars=None), meta())
    assert req.monto_estimado_ars is None
    adjudicado = next(d for d in req.datos_portal if d.campo == "monto_adjudicado")
    assert adjudicado.rotulo == "monto adjudicado (referencia histórica)"


def test_monto_estimado_del_portal_si_el_pliego_no_lo_trae() -> None:
    req, _, _ = aplicar_portal(requisitos(monto_estimado_ars=None), meta(monto_estimado=1_500_000))
    assert req.monto_estimado_ars == 1_500_000
    assert {d.campo: d.valor for d in req.datos_portal}["monto_estimado_ars"] == "1500000.00"
    _, conflictos, _ = aplicar_portal(requisitos(), meta(monto_estimado=1_500_000))
    assert "monto_estimado_ars" in conflictos[0]


def test_sin_metadata_no_cambia_nada() -> None:
    assert aplicar_portal(requisitos(), None) == (requisitos(), [], [])
    assert aplicar_portal(requisitos(), meta(numero_proceso=None))[0] == requisitos()
    assert valores_portal(meta(fecha_apertura=None, monto_adjudicado=None)) == {}


# --- validación de las citas al portal ---------------------------------------------------------
def _estado_con_portal(respuesta: str, **extra: Any) -> dict[str, Any]:
    req, _, _ = aplicar_portal(sin_apertura(), meta())
    return estado(requirements=[req], final_answer=respuesta) | extra


def _problemas(respuesta: str, pliegos: dict[str, PliegoMetadata] | None = None, **extra: Any) -> list[str]:
    pliegos = {LID: meta()} if pliegos is None else pliegos
    return [p for _, p in reglas_portal(_estado_con_portal(respuesta, **extra), pliegos)]


@pytest.mark.parametrize(
    "respuesta",
    [
        f"La apertura es el 2027-03-15 {ETIQUETA}.",
        f"La apertura es el 15/03/2027 {ETIQUETA}.",
        f"La apertura es el 15 de marzo de 2027 {ETIQUETA}.",
        f"Las consultas cierran el 2027-03-01 [{LID} p.6] y la apertura es el 2027-03-15 {ETIQUETA}.",
        f"Como referencia, el monto adjudicado (referencia histórica) fue $ 463.663.220,69 {ETIQUETA}.",
    ],
)
def test_citas_al_portal_correctas(respuesta: str) -> None:
    assert _problemas(respuesta) == []


def test_fecha_distinta_a_la_del_csv() -> None:
    assert "no coincide con metadata.csv" in _problemas(f"La apertura es el 2027-03-16 {ETIQUETA}.")[0]


def test_cita_al_portal_sin_valor() -> None:
    assert "no acompaña ningún valor" in _problemas(f"Según el portal {ETIQUETA}, hay que apurarse.")[0]


def test_cita_a_un_proceso_sin_datos() -> None:
    assert "sin datos del portal" in _problemas("La apertura es el 2027-03-15 [COMPR.AR 1-1-LPU99 (metadata.csv)].")[0]


def test_monto_adjudicado_sin_rotulo() -> None:
    problemas = _problemas(f"El monto es de $ 463.663.220,69 {ETIQUETA}.")
    assert any("sin el rótulo" in p for p in problemas)


def test_dato_del_portal_alterado() -> None:
    req, _, _ = aplicar_portal(sin_apertura(), meta())
    alterado = req.model_copy(
        update={"datos_portal": [DatoPortal(campo="fecha_apertura", valor="2027-03-16", numero_proceso=PROCESO)]}
    )
    problemas = reglas_portal(estado(requirements=[alterado], final_answer="Sin citas."), {LID: meta()})
    assert problemas[0][0] == "requirements" and "no coincide con metadata.csv" in problemas[0][1]


def test_la_fecha_de_referencia_puede_acompanar_la_cita() -> None:
    respuesta = f"Al 2027-03-08 faltan 7 días para la apertura del 2027-03-15 {ETIQUETA}."
    assert _problemas(respuesta, as_of_date="2027-03-08") == []


def test_extraer_y_parsear() -> None:
    assert extraer_citas_portal(f"x {ETIQUETA} y [COMPR.AR 84/26-0464-LPU25 (metadata.csv)]") == [
        PROCESO,
        "84/26-0464-LPU25",
    ]
    assert fechas_en("el 3 de septiembre de 2026 y el 1º de octubre del 2026") == {"2026-09-03", "2026-10-01"}


# --- proceso cerrado: análisis retrospectivo -----------------------------------------------------
async def test_proceso_cerrado_se_informa_y_no_castiga(settings: Settings) -> None:
    nodo = crear_nodo_eligibility(FakeLLM(), perfil, lambda: date(2027, 4, 1), settings)
    salida = await nodo(estado(requirements=[requisitos()]))
    [informe] = salida["eligibility"]
    assert informe.proceso_cerrado and informe.fecha_referencia == date(2027, 4, 1)
    assert not any(e.categoria == "plazo" for e in informe.evaluaciones)
    assert not any("venció" in b for b in informe.brechas) and "retrospectivo" in informe.avisos[0]
    assert "análisis retrospectivo" in salida["contributions"][0].summary

    cerrado = estado(requirements=[requisitos()], eligibility=[informe], final_answer="Conviene presentarse.")
    assert "análisis retrospectivo" in reglas_portal(cerrado, {})[0][1]
    dicho = cerrado | {"final_answer": "Proceso cerrado: análisis retrospectivo. Conviene presentarse."}
    assert reglas_portal(dicho, {}) == []


async def test_as_of_date_del_run_manda_sobre_el_reloj(settings: Settings) -> None:
    nodo = crear_nodo_eligibility(FakeLLM(), perfil, lambda: date(2027, 4, 1), settings)
    salida = await nodo(estado(requirements=[requisitos()], as_of_date="2027-03-08"))
    [informe] = salida["eligibility"]
    assert not informe.proceso_cerrado and informe.fecha_referencia == date(2027, 3, 8)
    plazo = next(e for e in informe.evaluaciones if e.categoria == "plazo")
    assert plazo.estado.value == "cumple" and "7 días corridos" in plazo.evidencia
    assert salida["contributions"][0].data["fecha_referencia"] == "2027-03-08"


def test_el_llm_no_puede_cambiar_la_fecha_de_referencia() -> None:
    req = requisitos()
    propia = Observacion("dias_hasta", {"fecha": "2027-03-15", "evento": "apertura"}, None, True)
    otra = Observacion("dias_hasta", {"fecha": "2027-03-15", "as_of_date": "2027-01-01"}, None, True)
    misma = Observacion("dias_hasta", {"fecha": "2027-03-15", "as_of_date": "2027-03-08"}, None, True)
    assert argumentos_validos(propia, req, date(2027, 3, 8)) and argumentos_validos(misma, req, date(2027, 3, 8))
    assert not argumentos_validos(otra, req, date(2027, 3, 8))


def test_entrada_y_contexto() -> None:
    entrada = initial_input("¿Conviene?", LID, date(2027, 3, 8))
    assert entrada["as_of_date"] == "2027-03-08"
    assert initial_input("¿Y la garantía?")["as_of_date"] is None  # cada run trae la suya
    assert fecha_referencia({"as_of_date": "2027-03-08"}) == date(2027, 3, 8)
    assert fecha_referencia({}, lambda: HOY) == HOY
    assert "FECHA DE REFERENCIA DEL ANÁLISIS (as_of_date): 2027-03-08" in context_for(
        estado(as_of_date="2027-03-08"), "eligibility"
    )
    req, _, _ = aplicar_portal(sin_apertura(), meta())
    contexto = context_for(estado(requirements=[req]), "synthesizer")
    assert "DATOS DEL PORTAL COMPR.AR" in contexto and ETIQUETA in contexto
