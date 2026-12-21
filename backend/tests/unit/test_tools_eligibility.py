"""Herramientas deterministas de elegibilidad: cuentas exactas y reglas sin LLM."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from langchain_core.messages import ToolMessage

from backend.domain.licitacion import EstadoRequisito, EvaluacionRequisito, Recomendacion, RequisitoExperiencia
from backend.tests.agent_fakes import EXPERIENCIA, HOY, perfil
from backend.tools.eligibility_tools import (
    EligibilityToolkit,
    ResultadoElegibilidad,
    ResultadoExperiencia,
    ResumenPerfil,
    calcular_garantia,
    comparar_experiencia,
    consolidar_informe,
    dias_habiles_entre,
    dias_hasta,
    evaluar_capacidad_financiera,
    evaluar_certificaciones,
    evaluar_provincia,
    evaluar_sipro,
)


def _evaluacion(estado: EstadoRequisito, excluyente: bool = True) -> EvaluacionRequisito:
    return EvaluacionRequisito(
        requisito=f"r-{estado}-{excluyente}",
        categoria="tecnico",
        excluyente=excluyente,
        estado=estado,
        evidencia="e",
        brecha="b" if estado is EstadoRequisito.NO_CUMPLE else None,
    )


# --- calcular_garantia --------------------------------------------------------
def test_garantia_exacta_al_centavo() -> None:
    calculo = calcular_garantia(120_000_000, 5, concepto="oferta", licitacion_id="pliego-x")
    assert calculo.valor == 6_000_000.0
    assert calculo.nombre == "garantia_oferta_ars"
    assert calculo.entradas == {"monto_ars": 120_000_000.0, "porcentaje": 5.0}
    # Con float puro 0.1 * 3 da 0.30000000000000004; con Decimal y redondeo bancario de centavos, no.
    assert calcular_garantia(Decimal("333.33"), 2.5).valor == 8.33
    assert calcular_garantia(0.1, 100).valor == 0.1


@pytest.mark.parametrize(("monto", "pct"), [(0, 5), (-1, 5), (100, 0), (100, 101)])
def test_garantia_rechaza_datos_invalidos(monto: float, pct: float) -> None:
    with pytest.raises(ValueError):
        calcular_garantia(monto, pct)


# --- plazos ---------------------------------------------------------------------
def test_dias_habiles_sin_fines_de_semana() -> None:
    lunes = date(2027, 2, 1)
    assert dias_habiles_entre(lunes, date(2027, 2, 8)) == 5  # una semana
    assert dias_habiles_entre(lunes, lunes) == 0
    assert dias_habiles_entre(date(2027, 2, 8), lunes) == -5


def test_dias_hasta_la_apertura() -> None:
    r = dias_hasta(date(2027, 3, 15), HOY, evento="apertura", licitacion_id="pliego-x")
    corridos, habiles = r.calculos
    assert (corridos.valor, corridos.unidad) == (42, "días corridos")
    assert habiles.valor == 30 and "sin feriados" in habiles.formula
    assert r.evaluacion is not None and r.evaluacion.estado is EstadoRequisito.CUMPLE
    assert r.riesgos == []


def test_apertura_pasada_es_analisis_retrospectivo_no_incumplimiento() -> None:
    """ADR 0010: un proceso cerrado no castiga a la empresa; se informa como retrospectivo."""
    r = dias_hasta(date(2027, 1, 20), HOY)
    assert r.proceso_cerrado and r.evaluacion is None and not r.riesgos
    assert "análisis retrospectivo" in r.avisos[0] and "as_of_date" in r.avisos[0]
    assert r.calculos[0].valor == -12 and r.calculos[0].entradas["fecha_referencia"] == HOY.isoformat()


def test_con_fecha_de_referencia_anterior_el_plazo_se_cumple() -> None:
    referencia = date(2027, 1, 13)  # 7 días antes de la apertura
    r = dias_hasta(date(2027, 1, 20), referencia)
    assert not r.proceso_cerrado and r.evaluacion is not None
    assert r.evaluacion.estado is EstadoRequisito.CUMPLE and "fecha de referencia: 2027-01-13" in r.evaluacion.evidencia


def test_informe_de_proceso_cerrado_no_pierde_puntaje_por_el_plazo() -> None:
    from backend.tests.agent_fakes import perfil
    from backend.tools.eligibility_tools import consolidar_informe, evaluar_sipro

    cerrado = consolidar_informe(
        "pliego-x-1", [evaluar_sipro(perfil())], [], fecha_referencia=HOY, proceso_cerrado=True, avisos=["a", "a"]
    )
    assert cerrado.puntaje == 100 and cerrado.recomendacion.value == "PRESENTARSE" and cerrado.avisos == ["a"]


def test_pocos_dias_habiles_es_riesgo_y_consultas_vencidas_avisan() -> None:
    assert "días hábiles" in dias_hasta(date(2027, 2, 4), HOY).riesgos[0]
    consultas = dias_hasta(date(2027, 1, 25), HOY, evento="consultas")
    assert consultas.evaluacion is None and "consultas venció" in consultas.riesgos[0]


# --- experiencia ----------------------------------------------------------------
def test_experiencia_que_cumple() -> None:
    r = comparar_experiencia(EXPERIENCIA, perfil(), HOY)
    assert r.evaluacion is not None and r.evaluacion.estado is EstadoRequisito.CUMPLE
    assert len(r.antecedentes_que_califican) == 2  # Mendoza 2025 y San Juan 2022
    assert r.calculos[0].valor == 2


def test_experiencia_que_no_cumple_explica_la_brecha() -> None:
    exigente = EXPERIENCIA.model_copy(update={"cantidad_minima_contratos": 3, "anios_ventana": 3})
    r = comparar_experiencia(exigente, perfil(), HOY)
    assert r.evaluacion is not None and r.evaluacion.estado is EstadoRequisito.NO_CUMPLE
    assert (
        r.evaluacion.brecha == "Faltan 2 antecedente(s) con rubro 'mesa de ayuda', monto ≥ $ 50.000.000,00, "
        f"desde {HOY.year - 3}, sector público."
    )


def test_experiencia_sin_criterios_queda_sin_datos() -> None:
    r = comparar_experiencia(RequisitoExperiencia(descripcion="Experiencia comprobable en el rubro"), perfil(), HOY)
    assert r.evaluacion is not None and r.evaluacion.estado is EstadoRequisito.SIN_DATOS


def test_rubro_por_raiz_comun() -> None:
    ciber = RequisitoExperiencia(descripcion="SOC", rubro="Servicios de ciberseguridad")
    r = comparar_experiencia(ciber, perfil(), HOY)
    assert r.evaluacion is not None and r.evaluacion.estado is EstadoRequisito.CUMPLE  # "Ciberseguridad" del perfil
    privado = ciber.model_copy(update={"sector_publico": True})
    assert comparar_experiencia(privado, perfil(), HOY).evaluacion.estado is EstadoRequisito.NO_CUMPLE  # type: ignore[union-attr]


# --- capacidad financiera -------------------------------------------------------
def test_capacidad_financiera_suficiente() -> None:
    r = evaluar_capacidad_financiera(120_000_000, perfil())
    nombres = {c.nombre: c.valor for c in r.calculos}
    assert nombres["liquidez_corriente"] == 2.0
    assert nombres["ratio_monto_facturacion"] == pytest.approx(0.0477, abs=1e-4)
    assert nombres["margen_capacidad_contratacion_ars"] == 2_480_000_000.0
    assert r.evaluacion is not None and r.evaluacion.estado is EstadoRequisito.CUMPLE and r.riesgos == []


def test_capacidad_insuficiente_es_excluyente_y_concentracion_es_riesgo() -> None:
    r = evaluar_capacidad_financiera(3_000_000_000, perfil())
    assert r.evaluacion is not None
    assert r.evaluacion.estado is EstadoRequisito.NO_CUMPLE and r.evaluacion.excluyente
    assert "no alcanza" in (r.evaluacion.brecha or "")
    assert "facturación anual promedio" in r.riesgos[0]
    with pytest.raises(ValueError):
        evaluar_capacidad_financiera(0, perfil())


# --- controles sin herramienta ---------------------------------------------------
def test_certificaciones_vigente_vencida_y_ausente() -> None:
    evals = evaluar_certificaciones(
        ["Certificado ISO 9001 vigente", "ISO/IEC 27001", "Nivel CMMI 3", "ISO 14001", "Otra vez ISO 9001"],
        perfil(),
        HOY,
    )
    estados = {e.requisito: e.estado for e in evals}
    assert estados == {
        "Certificado ISO 9001 vigente": EstadoRequisito.CUMPLE,
        "ISO/IEC 27001": EstadoRequisito.CUMPLE,
        "Nivel CMMI 3": EstadoRequisito.NO_CUMPLE,  # venció el 2026-06-30
        "ISO 14001": EstadoRequisito.NO_CUMPLE,  # no la tiene
    }


def test_sipro_y_provincia() -> None:
    assert evaluar_sipro(perfil()).estado is EstadoRequisito.CUMPLE
    assert evaluar_provincia(None, perfil()) is None
    assert evaluar_provincia("Mendoza", perfil()).estado is EstadoRequisito.CUMPLE  # type: ignore[union-attr]
    salta = evaluar_provincia("Salta", perfil())
    assert salta is not None and salta.estado is EstadoRequisito.NO_CUMPLE and not salta.excluyente


# --- consolidación ------------------------------------------------------------
def test_puntaje_ponderado_y_recomendaciones() -> None:
    cumple, sin_datos, no_cumple = EstadoRequisito.CUMPLE, EstadoRequisito.SIN_DATOS, EstadoRequisito.NO_CUMPLE
    todo_bien = consolidar_informe("pliego-x", [_evaluacion(cumple), _evaluacion(cumple, False)], [])
    assert (todo_bien.puntaje, todo_bien.recomendacion) == (100, Recomendacion.PRESENTARSE)

    # excluyente sin datos (2 x 0,5) + deseable que cumple (1 x 1) = 2 de 3 -> 67
    con_riesgo = consolidar_informe("pliego-x", [_evaluacion(sin_datos), _evaluacion(cumple, False)], [])
    assert (con_riesgo.puntaje, con_riesgo.recomendacion) == (67, Recomendacion.PRESENTARSE_CON_RIESGOS)
    assert con_riesgo.riesgos == [f"Sin datos para verificar: r-{sin_datos}-True."]

    falla_deseable = consolidar_informe("pliego-x", [_evaluacion(cumple), _evaluacion(no_cumple, False)], [])
    assert falla_deseable.recomendacion is Recomendacion.PRESENTARSE_CON_RIESGOS and falla_deseable.brechas == ["b"]

    falla_excluyente = consolidar_informe("pliego-x", [_evaluacion(no_cumple), _evaluacion(cumple, False)], [])
    assert (falla_excluyente.puntaje, falla_excluyente.recomendacion) == (33, Recomendacion.NO_PRESENTARSE)

    solo_riesgo = consolidar_informe("pliego-x", [_evaluacion(cumple)], ["poco plazo", "poco plazo"])
    assert solo_riesgo.recomendacion is Recomendacion.PRESENTARSE_CON_RIESGOS and solo_riesgo.riesgos == ["poco plazo"]


# --- herramientas LangChain -----------------------------------------------------
def _invocar(tool: object, args: dict[str, object]) -> ToolMessage:
    mensaje = tool.invoke({"type": "tool_call", "id": "c1", "name": tool.name, "args": args})  # type: ignore[attr-defined]
    assert isinstance(mensaje, ToolMessage)
    return mensaje


def test_herramientas_devuelven_json_y_artefacto_pydantic() -> None:
    tools = {t.name: t for t in EligibilityToolkit(perfil, lambda: HOY, licitacion_id="pliego-x").tools()}
    assert set(tools) == {
        "calcular_garantia",
        "dias_hasta",
        "comparar_experiencia",
        "evaluar_capacidad_financiera",
        "cargar_perfil_empresa",
    }

    garantia = _invocar(tools["calcular_garantia"], {"monto_ars": 1000, "porcentaje": 5})
    assert isinstance(garantia.artifact, ResultadoElegibilidad)
    assert garantia.artifact.calculos[0].valor == 50.0 and garantia.artifact.calculos[0].licitacion_id == "pliego-x"
    assert '"valor":50.0' in garantia.content  # el LLM lee JSON, no un repr()

    plazo = _invocar(tools["dias_hasta"], {"fecha": "2027-03-15", "evento": "apertura"})
    assert plazo.artifact.calculos[0].valor == 42

    experiencia = _invocar(tools["comparar_experiencia"], {"requisito": EXPERIENCIA.model_dump(mode="json")})
    assert isinstance(experiencia.artifact, ResultadoExperiencia) and experiencia.artifact.ok

    capacidad = _invocar(tools["evaluar_capacidad_financiera"], {"monto_ars": 120_000_000})
    assert capacidad.artifact.evaluacion.estado is EstadoRequisito.CUMPLE

    resumen = _invocar(tools["cargar_perfil_empresa"], {})
    assert isinstance(resumen.artifact, ResumenPerfil)
    assert resumen.artifact.razon_social == "Andes Tecnología S.A."
    assert any("CMMI" in c for c in resumen.artifact.certificaciones_vencidas)


def test_un_error_se_informa_al_llm_en_vez_de_cortar_el_bucle() -> None:
    def sin_perfil() -> object:
        raise FileNotFoundError("perfil_empresa.json")

    tools = {t.name: t for t in EligibilityToolkit(sin_perfil, lambda: HOY).tools()}  # type: ignore[arg-type]
    for nombre, args in (
        ("calcular_garantia", {"monto_ars": 1000, "porcentaje": 500}),
        ("comparar_experiencia", {"requisito": EXPERIENCIA.model_dump(mode="json")}),
        ("evaluar_capacidad_financiera", {"monto_ars": 10}),
        ("cargar_perfil_empresa", {}),
    ):
        salida = _invocar(tools[nombre], args).artifact
        assert salida.ok is False and salida.error, nombre
