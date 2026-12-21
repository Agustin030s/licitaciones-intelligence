"""Agente de elegibilidad: cruza los requisitos del pliego con el perfil de la empresa.

El LLM (Haiku) solo ELIGE qué herramienta llamar y con qué datos; nunca hace
cuentas ni decide la recomendación. Después el código:
1. acepta un resultado de herramienta solo si sus argumentos coinciden con los
   requisitos extraídos (precedencia: texto del documento > lo que proponga el LLM);
2. completa los controles que el LLM no llamó (cobertura mínima garantizada);
3. agrega los controles sin herramienta (SIPRO, provincia, certificaciones);
4. consolida puntaje y recomendación con `consolidar_informe` (determinista).
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from typing import Any

from langchain_core.messages import AIMessage

from backend.core.config import Settings
from backend.domain.company import PerfilEmpresa
from backend.domain.licitacion import (
    Calculo,
    EstadoRequisito,
    EvaluacionRequisito,
    RequisitoExperiencia,
    RequisitosLicitacion,
)
from backend.tools.eligibility_tools import (
    EligibilityToolkit,
    ResultadoElegibilidad,
    calcular_garantia,
    comparar_experiencia,
    consolidar_informe,
    dias_hasta,
    evaluar_capacidad_financiera,
    evaluar_certificaciones,
    evaluar_provincia,
    evaluar_sipro,
)

from .base import EjecucionReAct, Nodo, Observacion, agente_iniciado, agente_terminado, ejecutar_react
from .state import Contribution, context_for, fecha_referencia, licitacion_objetivo, requisitos_vigentes, turno

SYSTEM_PROMPT = """Sos el AGENTE DE ELEGIBILIDAD. Evaluás si Andes Tecnología S.A. puede presentarse a una
licitación cruzando los REQUISITOS DEL PLIEGO con el perfil de la empresa.

NUNCA hagas cuentas: usá las herramientas.
- cargar_perfil_empresa: para conocer a la empresa.
- comparar_experiencia: una vez por cada requisito de experiencia (pasalo TAL CUAL figura en los requisitos).
- calcular_garantia: garantía de oferta y de cumplimiento, con el monto estimado y el % del pliego.
- dias_hasta: para la fecha de apertura y la de consultas (mide contra la FECHA DE REFERENCIA del
  análisis; no pases as_of_date: el sistema ya usa la del run).
- evaluar_capacidad_financiera: con el monto estimado.
Usá exactamente los valores de los requisitos. Si un dato falta (null), no lo inventes: no llames la herramienta.
Al terminar respondé en una o dos oraciones qué evaluaste."""

_TOL = 1e-6


def _igual(a: Any, b: float | None) -> bool:
    try:
        return b is not None and abs(float(a) - b) <= _TOL * max(1.0, abs(b))
    except (TypeError, ValueError):
        return False


def argumentos_validos(obs: Observacion, req: RequisitosLicitacion, referencia: date | None = None) -> bool:
    """¿El LLM llamó la herramienta con los datos del pliego (y la fecha de referencia del run)?
    Si no, el resultado no se usa."""
    a = obs.args
    if obs.herramienta == "calcular_garantia":
        pct = {"oferta": req.garantia_oferta_pct, "cumplimiento": req.garantia_cumplimiento_pct}.get(
            a.get("concepto", "oferta")
        )
        return _igual(a.get("monto_ars"), req.monto_estimado_ars) and (pct is None or _igual(a.get("porcentaje"), pct))
    if obs.herramienta == "dias_hasta":
        esperada = {"apertura": req.plazos.fecha_apertura, "consultas": req.plazos.fecha_limite_consultas}.get(
            a.get("evento", "apertura")
        )
        otra_referencia = (
            a.get("as_of_date") not in (None, "")
            and referencia is not None
            and (str(a.get("as_of_date")) != referencia.isoformat())
        )
        return not otra_referencia and (esperada is None or str(a.get("fecha")) == esperada.isoformat())
    if obs.herramienta == "comparar_experiencia":
        try:
            pedido = RequisitoExperiencia.model_validate(a.get("requisito"))
        except ValueError:
            return False
        return pedido in req.experiencia_exigida
    if obs.herramienta == "evaluar_capacidad_financiera":
        return _igual(a.get("monto_ars"), req.monto_estimado_ars)
    return True


def resultados_aceptados(
    ejecucion: EjecucionReAct, req: RequisitosLicitacion, referencia: date | None = None
) -> tuple[list[ResultadoElegibilidad], list[str]]:
    aceptados, descartados = [], []
    for obs in ejecucion.observaciones:
        if not isinstance(obs.artifact, ResultadoElegibilidad) or not obs.artifact.ok:
            continue
        if argumentos_validos(obs, req, referencia):
            aceptados.append(obs.artifact)
        else:
            descartados.append(f"{obs.herramienta}({obs.args}) no usa los datos del pliego")
    return aceptados, descartados


def controles_faltantes(
    req: RequisitosLicitacion, perfil: PerfilEmpresa, hoy: date, hechos: list[ResultadoElegibilidad]
) -> tuple[list[ResultadoElegibilidad], list[str]]:
    """Lo que el LLM no calculó lo calcula el código: el informe no depende de que se "acuerde"."""
    nombres = {c.nombre for r in hechos for c in r.calculos}
    evaluados = {r.evaluacion.requisito for r in hechos if r.evaluacion}
    lid = req.licitacion_id
    extra: list[ResultadoElegibilidad] = []
    completados: list[str] = []
    monto = req.monto_estimado_ars

    for concepto, pct in (("oferta", req.garantia_oferta_pct), ("cumplimiento", req.garantia_cumplimiento_pct)):
        if monto and pct and f"garantia_{concepto}_ars" not in nombres:
            extra.append(
                ResultadoElegibilidad(calculos=[calcular_garantia(monto, pct, concepto=concepto, licitacion_id=lid)])
            )
            completados.append(f"garantia_{concepto}")
    for evento, fecha in (("apertura", req.plazos.fecha_apertura), ("consultas", req.plazos.fecha_limite_consultas)):
        if fecha and f"dias_hasta_{evento}" not in nombres:
            extra.append(dias_hasta(fecha, hoy, evento=evento, licitacion_id=lid))
            completados.append(f"dias_hasta_{evento}")
    if req.plazos.fecha_apertura is None:
        extra.append(
            ResultadoElegibilidad(
                evaluacion=EvaluacionRequisito(
                    requisito="Presentar la oferta antes de la apertura",
                    categoria="plazo",
                    excluyente=True,
                    estado=EstadoRequisito.SIN_DATOS,
                    evidencia="El pliego consultado no informa la fecha de apertura.",
                )
            )
        )
    if monto and "ratio_monto_facturacion" not in nombres:
        extra.append(evaluar_capacidad_financiera(monto, perfil, licitacion_id=lid))
        completados.append("capacidad_financiera")
    elif not monto:
        extra.append(
            ResultadoElegibilidad(
                evaluacion=EvaluacionRequisito(
                    requisito="Capacidad económico-financiera para el monto estimado",
                    categoria="financiero",
                    excluyente=False,
                    estado=EstadoRequisito.SIN_DATOS,
                    evidencia="El pliego consultado no informa el monto estimado.",
                )
            )
        )
    for exp in req.experiencia_exigida:
        if exp.descripcion not in evaluados:
            extra.append(comparar_experiencia(exp, perfil, hoy))
            completados.append(f"experiencia: {exp.descripcion[:40]}")
    return extra, completados


def armar_informe(
    req: RequisitosLicitacion, perfil: PerfilEmpresa, hoy: date, aceptados: list[ResultadoElegibilidad]
) -> tuple[Any, list[Calculo], list[str]]:
    extra, completados = controles_faltantes(req, perfil, hoy, aceptados)
    resultados = [*aceptados, *extra]
    # Una evaluación por requisito (la última gana) y un cálculo por nombre.
    evaluaciones: dict[tuple[str, str], EvaluacionRequisito] = {}
    for r in resultados:
        if r.evaluacion:
            evaluaciones[(r.evaluacion.categoria, r.evaluacion.requisito)] = r.evaluacion
    for e in [
        evaluar_sipro(perfil),
        evaluar_provincia(req.provincia_ejecucion, perfil),
        *evaluar_certificaciones(req.documentacion_requerida, perfil, hoy),
    ]:
        if e is not None:
            evaluaciones[(e.categoria, e.requisito)] = e
    calculos = {
        c.nombre: c.model_copy(update={"licitacion_id": req.licitacion_id}) for r in resultados for c in r.calculos
    }
    cerrado = any(r.proceso_cerrado for r in resultados)
    riesgos = [x for r in resultados for x in r.riesgos]
    if cerrado:
        # En un proceso ya cerrado, "venció el plazo de consultas" tampoco es un riesgo de la empresa.
        riesgos = [x for x in riesgos if "plazo de consultas venció" not in x]
    informe = consolidar_informe(
        req.licitacion_id,
        list(evaluaciones.values()),
        riesgos,
        fecha_referencia=hoy,
        proceso_cerrado=cerrado,
        avisos=[x for r in resultados for x in r.avisos],
    )
    return informe, list(calculos.values()), completados


def crear_nodo_eligibility(
    llm: Any, perfil: Callable[[], PerfilEmpresa], hoy: Callable[[], date], settings: Settings
) -> Nodo:
    async def eligibility(state: dict[str, Any]) -> dict[str, Any]:
        t, paso = turno(state), state.get("step_count", 0)
        t0 = agente_iniciado("eligibility", state.get("current_instruction"))
        lid = licitacion_objetivo(state)
        req = requisitos_vigentes(state, lid)
        if req is None:
            resumen = "No hay requisitos extraídos para evaluar la elegibilidad."
            agente_terminado("eligibility", t0, resumen)
            return {
                "contributions": [
                    Contribution(
                        agent="eligibility",
                        turn=t,
                        step=paso,
                        summary=resumen,
                        data={"sin_requisitos": True, "licitacion_id": lid},
                    )
                ]
            }

        referencia = fecha_referencia(state, hoy)
        kit = EligibilityToolkit(perfil, lambda: referencia, licitacion_id=req.licitacion_id)
        ejecucion = await ejecutar_react(
            "eligibility", llm, kit.tools(), SYSTEM_PROMPT, context_for(state, "eligibility"), settings.max_agent_steps
        )
        aceptados, descartados = resultados_aceptados(ejecucion, req, referencia)
        informe, calculos, completados = armar_informe(req, perfil(), referencia, aceptados)

        resumen = (
            f"{req.licitacion_id}: {informe.recomendacion.value} (puntaje {informe.puntaje}/100), "
            f"{len(informe.brechas)} brecha(s) y {len(informe.riesgos)} riesgo(s)"
            + (" — proceso cerrado: análisis retrospectivo." if informe.proceso_cerrado else ".")
        )
        contribucion = Contribution(
            agent="eligibility",
            turn=t,
            step=paso,
            summary=resumen,
            data={
                "licitacion_id": req.licitacion_id,
                "recomendacion": informe.recomendacion.value,
                "puntaje": informe.puntaje,
                "fecha_referencia": referencia.isoformat(),
                "proceso_cerrado": informe.proceso_cerrado,
                "descartados": descartados,
                "completados_por_codigo": completados,
                "herramientas": ejecucion.herramientas_usadas,
                "pasos_llm": ejecucion.pasos,
            },
            sources=sorted({c.etiqueta for c in req.citas}),
        )
        agente_terminado("eligibility", t0, resumen)
        return {
            "eligibility": [informe],
            "calculations": calculos,
            "contributions": [contribucion],
            "messages": [AIMessage(content=f"[eligibility] {resumen}", name="eligibility")],
        }

    return eligibility
