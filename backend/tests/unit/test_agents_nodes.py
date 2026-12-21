"""Especialistas en aislamiento: bucle ReAct con herramientas reales y LLM simulado."""

from __future__ import annotations

from datetime import date
from typing import Any

from backend.agents.base import Observacion, normalizar_texto
from backend.agents.eligibility_agent import argumentos_validos, armar_informe, crear_nodo_eligibility
from backend.agents.requirements_agent import crear_nodo_requirements, pista_metadata, verificar_requisitos
from backend.agents.research_agent import HallazgoExtraido, SalidaInvestigacion, crear_nodo_research
from backend.agents.synthesizer_agent import crear_nodo_synthesizer
from backend.core.config import Settings
from backend.domain.licitacion import Plazos, Recomendacion
from backend.rag.models import PliegoMetadata
from backend.tests.agent_fakes import (
    CITA_GARANTIA,
    CITA_NORMA,
    EXPERIENCIA,
    HOY,
    LID,
    NORMA_DOC,
    RESPUESTA_OK,
    FakeLLM,
    extraccion,
    guion_react,
    llamada,
    llms_escenario,
    perfil,
    requisitos,
    toolkit,
)
from backend.tools.eligibility_tools import ResultadoElegibilidad, calcular_garantia


def estado(**campos: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "task": "¿Nos conviene presentarnos?",
        "turn": 1,
        "step_count": 1,
        "licitacion_id": LID,
        "current_instruction": "Hacé tu parte.",
        "contributions": [],
        "findings": [],
        "requirements": [],
        "eligibility": [],
        "calculations": [],
    }
    return base | campos


# --- research ---------------------------------------------------------------------
async def test_research_descarta_citas_que_no_estan_en_la_pagina(settings: Settings) -> None:
    inventada = HallazgoExtraido(
        claim="La garantía es del 3 %.", quote="garantía del tres por ciento (3%)", doc_id=NORMA_DOC, page=80
    )
    buena = HallazgoExtraido(claim="La garantía es del 5 %.", quote=CITA_NORMA, doc_id=NORMA_DOC, page=80)
    otra_pagina = HallazgoExtraido(claim="Igual, pero en otra página.", quote=CITA_NORMA, doc_id=NORMA_DOC, page=81)

    def estructurado(schema: Any, entrada: Any) -> SalidaInvestigacion:
        return SalidaInvestigacion(
            findings=[inventada, buena, otra_pagina], resumen="Encontré la garantía.", sin_resultados=False
        )

    llm = FakeLLM(
        responder=guion_react(llamada("buscar_en_normativa", {"consulta": "garantía de mantenimiento"})),
        estructurado=estructurado,
    )
    salida = await crear_nodo_research(llm, toolkit(), settings)(estado())
    assert [(f.doc_id, f.page, f.doc_type) for f in salida["findings"]] == [(NORMA_DOC, 80, "normativa")]
    datos = salida["contributions"][0].data
    assert len(datos["descartados"]) == 2 and not datos["sin_resultados"]
    assert datos["herramientas"] == ["buscar_en_normativa"]
    assert {s.etiqueta for s in salida["sources"]} >= {f"[{NORMA_DOC} p.80]"}


async def test_research_sin_herramientas_no_inventa(settings: Settings) -> None:
    llm = FakeLLM(responder=guion_react(final="No sé."), estructurado=lambda s, e: None)
    salida = await crear_nodo_research(llm, toolkit(), settings)(estado())
    assert salida["findings"] == [] and salida["contributions"][0].data["sin_resultados"]
    assert llm.llamadas_estructuradas == 0  # sin observaciones no hay nada que extraer


async def test_research_tolera_una_extraccion_que_falla_dos_veces(settings: Settings) -> None:
    def roto(schema: Any, entrada: Any) -> Any:
        raise ValueError("JSON truncado")

    llm = FakeLLM(responder=guion_react(llamada("buscar_en_normativa", {"consulta": "garantía"})), estructurado=roto)
    salida = await crear_nodo_research(llm, toolkit(), settings)(estado())
    assert llm.llamadas_estructuradas == 2 and salida["findings"] == []
    assert "JSON truncado" in salida["contributions"][0].data["error"]


# --- requirements -------------------------------------------------------------------
def _paginas() -> dict[tuple[str, int], str]:
    from backend.tests.agent_fakes import cargar_corpus

    pliego = cargar_corpus()["documentos"][0]
    return {(LID, int(p)): normalizar_texto(t) for p, t in pliego["paginas"].items()}


def test_verificar_requisitos_conserva_lo_que_figura_en_el_texto() -> None:
    req, notas = verificar_requisitos(requisitos(), _paginas(), LID)
    assert req == requisitos() and notas == []


def test_verificar_requisitos_anula_valores_que_no_figuran() -> None:
    inventado = requisitos(
        licitacion_id="pliego-otro-2026",
        monto_estimado_ars=99_000_000,
        garantia_oferta_pct=3,
        plazos=Plazos(fecha_apertura=date(2027, 4, 1), mantenimiento_oferta_dias=90),
        citas=[*requisitos().citas, {"doc_id": LID, "page": 3, "texto": "texto que no está en el pliego"}],
    )
    req, notas = verificar_requisitos(inventado, _paginas(), LID)
    assert req.licitacion_id == LID
    assert (req.monto_estimado_ars, req.garantia_oferta_pct, req.garantia_cumplimiento_pct) == (None, None, 10)
    assert req.plazos == Plazos()
    assert {c.campo for c in req.campos_faltantes} == {
        "monto_estimado_ars",
        "garantia_oferta_pct",
        "plazos.mantenimiento_oferta_dias",
        "plazos.fecha_apertura",
    }
    assert len(req.citas) == 5 and any("descartadas" in n for n in notas)


def test_pista_metadata() -> None:
    assert pista_metadata(None) == ""
    meta = PliegoMetadata(id=LID, organismo="Org", garantia_oferta_pct=5)
    assert "garantia_oferta_pct (COMPR.AR): 5.0" in pista_metadata(meta)


async def test_nodo_requirements_extrae_y_verifica(settings: Settings) -> None:
    salida = await crear_nodo_requirements(llms_escenario().requirements, toolkit(), {}, settings)(estado())
    [req] = salida["requirements"]
    assert req.garantia_oferta_pct == 5 and req.campos_faltantes == []
    assert salida["contributions"][0].sources == [f"[{LID} p.3]", f"[{LID} p.5]", f"[{LID} p.6]"]


async def test_nodo_requirements_sin_licitacion(settings: Settings) -> None:
    salida = await crear_nodo_requirements(FakeLLM(), toolkit(), {}, settings)(estado(licitacion_id=None))
    assert salida["contributions"][0].data == {"sin_objetivo": True} and "requirements" not in salida


async def test_nodo_requirements_extraccion_fallida(settings: Settings) -> None:
    def invalido(schema: Any, entrada: Any) -> Any:
        return extraccion(schema, garantia_oferta_pct=0.05)  # 5 % mal expresado: el dominio lo rechaza

    llm = FakeLLM(responder=guion_react(llamada("buscar_en_pliegos", {"consulta": "garantía"})), estructurado=invalido)
    salida = await crear_nodo_requirements(llm, toolkit(), {}, settings)(estado())
    assert "requirements" not in salida and salida["contributions"][0].data["error"]


# --- eligibility --------------------------------------------------------------------
def test_argumentos_deben_coincidir_con_el_pliego() -> None:
    req = requisitos()
    ok = Observacion("calcular_garantia", {"monto_ars": 120_000_000, "porcentaje": 5, "concepto": "oferta"}, None, True)
    otro_pct = Observacion("calcular_garantia", {"monto_ars": 120_000_000, "porcentaje": 3}, None, True)
    assert argumentos_validos(ok, req) and not argumentos_validos(otro_pct, req)
    assert argumentos_validos(Observacion("dias_hasta", {"fecha": "2027-03-15", "evento": "apertura"}, None, True), req)
    assert not argumentos_validos(Observacion("dias_hasta", {"fecha": "2027-03-16"}, None, True), req)
    exp = EXPERIENCIA.model_dump(mode="json")
    assert argumentos_validos(Observacion("comparar_experiencia", {"requisito": exp}, None, True), req)
    exp_mod = exp | {"cantidad_minima_contratos": 1}
    assert not argumentos_validos(Observacion("comparar_experiencia", {"requisito": exp_mod}, None, True), req)
    assert not argumentos_validos(Observacion("comparar_experiencia", {"requisito": "texto"}, None, True), req)
    assert not argumentos_validos(Observacion("evaluar_capacidad_financiera", {"monto_ars": 1}, None, True), req)


def test_el_codigo_completa_los_controles_que_el_llm_no_llamo() -> None:
    informe, calculos, completados = armar_informe(requisitos(), perfil(), HOY, [])
    assert informe.recomendacion is Recomendacion.PRESENTARSE and informe.puntaje == 100
    nombres = {c.nombre for c in calculos}
    assert {"garantia_oferta_ars", "garantia_cumplimiento_ars", "dias_hasta_apertura", "liquidez_corriente"} <= nombres
    assert all(c.licitacion_id == LID for c in calculos)
    assert "garantia_oferta" in completados and any(x.startswith("experiencia") for x in completados)
    categorias = {e.categoria for e in informe.evaluaciones}
    assert categorias == {"plazo", "financiero", "experiencia", "documental", "tecnico"}


def test_sin_monto_ni_fecha_queda_con_riesgos() -> None:
    req = requisitos(monto_estimado_ars=None, plazos=Plazos(), documentacion_requerida=[])
    informe, calculos, _ = armar_informe(req, perfil(), HOY, [])
    assert informe.recomendacion is Recomendacion.PRESENTARSE_CON_RIESGOS
    assert any("monto estimado" in r or "Capacidad" in r for r in informe.riesgos)
    assert not any(c.nombre.startswith("garantia") for c in calculos)


def test_no_se_duplica_lo_que_el_llm_ya_calculo() -> None:
    hecho = ResultadoElegibilidad(calculos=[calcular_garantia(120_000_000, 5, licitacion_id=LID)])
    _, _, completados = armar_informe(requisitos(), perfil(), HOY, [hecho])
    assert "garantia_oferta" not in completados and "garantia_cumplimiento" in completados


async def test_nodo_eligibility_descarta_argumentos_inventados(settings: Settings) -> None:
    llm = FakeLLM(
        responder=guion_react(
            llamada("calcular_garantia", {"monto_ars": 100_000_000, "porcentaje": 5, "concepto": "oferta"}),
            llamada("cargar_perfil_empresa", {}),
        )
    )
    nodo = crear_nodo_eligibility(llm, perfil, lambda: HOY, settings)
    salida = await nodo(estado(requirements=[requisitos()]))
    [informe] = salida["eligibility"]
    garantia = next(c for c in salida["calculations"] if c.nombre == "garantia_oferta_ars")
    assert garantia.valor == 6_000_000  # lo recalculó el código con el monto del pliego, no 5.000.000
    datos = salida["contributions"][0].data
    assert len(datos["descartados"]) == 1 and "garantia_oferta" in datos["completados_por_codigo"]
    assert informe.recomendacion is Recomendacion.PRESENTARSE


async def test_nodo_eligibility_sin_requisitos(settings: Settings) -> None:
    salida = await crear_nodo_eligibility(FakeLLM(), perfil, lambda: HOY, settings)(estado())
    assert salida["contributions"][0].data["sin_requisitos"] and "eligibility" not in salida


# --- synthesizer --------------------------------------------------------------------
async def test_synthesizer_redacta_con_citas() -> None:
    salida = await crear_nodo_synthesizer(llms_escenario().synthesizer)(estado(requirements=[requisitos()]))
    assert salida["final_answer"] == RESPUESTA_OK
    assert salida["contributions"][0].sources == [f"[{NORMA_DOC} p.80]", f"[{LID} p.3]", f"[{LID} p.5]", f"[{LID} p.6]"]
    assert CITA_GARANTIA  # el escenario cita la garantía del pliego
