"""Agente de requisitos: extrae `RequisitosLicitacion` del pliego en análisis.

Objeto, monto estimado, garantías, plazos, experiencia, documentación, criterios
de evaluación y penalidades. Lo que no está en el pliego queda en None CON EL
MOTIVO (campos_faltantes): un "no encontrado" explícito vale más que un valor
inventado.

La extracción se hace en DOS pedidos en paralelo con esquemas propios, planos y con todos los
campos obligatorios (`DatosPliego` y `ExperienciaPliego`), y el código arma el modelo de dominio.
El esquema de dominio entero (22 campos opcionales, 15 uniones y objetos anidados) excede el límite
interno de complejidad de la salida estructurada de Anthropic: la API responde
"400 Schema is too complex" aunque cumpla los límites explícitos (24 opcionales y 16 uniones por
request). Es la estrategia que indica la documentación: campos `required` y pedidos separados.

Grounding en código, después de la extracción:
- se descartan las citas que no figuran en la página que se leyó;
- cada número (monto, porcentajes, días) y cada fecha deben aparecer en el
  texto consultado; si no, el campo vuelve a None con el motivo.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import date
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from pydantic import BaseModel, Field, ValidationError

from backend.core.config import Settings
from backend.domain.licitacion import (
    CampoFaltante,
    Cita,
    DatoPortal,
    Plazos,
    RequisitoExperiencia,
    RequisitosLicitacion,
)
from backend.rag.models import PliegoMetadata
from backend.tools.search_tools import SearchToolkit

from .base import (
    Nodo,
    agente_iniciado,
    agente_terminado,
    cita_verificada,
    ejecutar_react,
    extraer,
    fuentes_observadas,
    observaciones_como_texto,
    paginas_observadas,
)
from .numbers import UNIDAD_DIAS, UNIDAD_PORCENTAJE, fecha_presente, numero_presente
from .state import Contribution, context_for, licitacion_objetivo, turno

SYSTEM_PROMPT = """Sos el AGENTE DE REQUISITOS. Leés UN pliego de licitación pública argentina y buscás:
objeto, monto estimado, garantía de oferta (%), garantía de cumplimiento (%), plazos (fecha límite de
consultas, fecha de apertura, días de mantenimiento de oferta), experiencia exigida, documentación,
criterios de evaluación, penalidades y provincia de ejecución.

Usá buscar_en_pliegos con consultas cortas (una por tema) y leer_pagina para verificar. Los pliegos
de COMPR.AR suelen tener las garantías y plazos en las cláusulas particulares, y la experiencia en
los requisitos de admisibilidad. No completes nada con conocimiento propio."""

EXTRACTION_PROMPT = """Completá los datos del pliego SOLO con lo que figura en los RESULTADOS DE HERRAMIENTAS.
- Porcentajes como número: 5 significa 5 %. Montos en pesos, como número (sin separadores).
- Por cada dato informado agregá en `citas` un fragmento COPIADO LITERALMENTE con su doc_id y page.
- Si un dato no aparece, ponelo en null y agregalo a campos_faltantes con el motivo
  (ej. "el pliego remite a un anexo no publicado"). Para las fechas y los días de mantenimiento
  de oferta usá 'plazos.<campo>' (ej. 'plazos.fecha_apertura').
- Las listas sin datos van vacías. No pongas en campos_faltantes un campo que sí completaste.
- La experiencia exigida NO va acá: se extrae aparte."""

EXPERIENCIA_PROMPT = """Extraé SOLO la experiencia o los antecedentes que exige el pliego al oferente, con lo que
figura en los RESULTADOS DE HERRAMIENTAS (no la del personal ni la de la empresa).
- Un elemento por requisito. Lo que el texto no precisa (rubro, cantidad de contratos, monto mínimo,
  antigüedad en años, si deben ser del sector público) va en null.
- Montos en pesos, como número. Por cada requisito agregá en `citas` el fragmento COPIADO LITERALMENTE.
- Si el pliego no exige experiencia, devolvé las listas vacías."""


# --- Esquemas que ve el LLM: planos, con todos los campos obligatorios --------------------
class CitaExtraida(BaseModel):
    doc_id: str = Field(description="ID del documento, tal como figura en los resultados.")
    page: int = Field(description="Número de página.")
    texto: str = Field(description="Fragmento COPIADO LITERALMENTE del documento.")


class DatosPliego(BaseModel):
    """Pedido 1 de 2: todo salvo la experiencia. 10 uniones (X | null), 0 campos opcionales."""

    objeto: str | None
    organismo: str | None
    numero_proceso: str | None
    monto_estimado_ars: float | None = Field(description="Presupuesto oficial en pesos.")
    garantia_oferta_pct: float | None = Field(description="Porcentaje sobre la oferta (5 = 5 %).")
    garantia_cumplimiento_pct: float | None = Field(description="Porcentaje sobre lo adjudicado (10 = 10 %).")
    fecha_limite_consultas: date | None
    fecha_apertura: date | None
    mantenimiento_oferta_dias: int | None = Field(description="Días corridos de mantenimiento de la oferta.")
    provincia_ejecucion: str | None
    documentacion_requerida: list[str]
    criterios_evaluacion: list[str]
    penalidades: list[str]
    citas: list[CitaExtraida]
    campos_faltantes: list[CampoFaltante]


class ExperienciaExtraida(BaseModel):
    descripcion: str
    rubro: str | None
    cantidad_minima_contratos: int | None
    monto_minimo_ars: float | None = Field(description="Monto mínimo de cada antecedente, en pesos.")
    anios_ventana: int | None = Field(description="Antigüedad máxima de los antecedentes, en años.")
    sector_publico: bool | None


class ExperienciaPliego(BaseModel):
    """Pedido 2 de 2: la experiencia exigida. 5 uniones, 0 campos opcionales."""

    experiencia_exigida: list[ExperienciaExtraida]
    citas: list[CitaExtraida]


ESQUEMAS_LLM: tuple[type[BaseModel], ...] = (DatosPliego, ExperienciaPliego)


def _citas_validas(citas: list[CitaExtraida]) -> list[Cita]:
    """Sin duplicados (los dos pedidos pueden citar el mismo fragmento). Las que no cumplen el
    formato (doc_id inválido, página 0) se descartan: igual se descartarían al verificarlas."""
    validas: dict[tuple[str, int, str], Cita] = {}
    for c in citas:
        try:
            validas.setdefault((c.doc_id, c.page, c.texto), Cita.model_validate(c.model_dump()))
        except ValidationError:
            continue
    return list(validas.values())


def componer_requisitos(
    licitacion_id: str, datos: DatosPliego, experiencia: ExperienciaPliego | None, error_experiencia: str | None
) -> RequisitosLicitacion:
    """Une los dos pedidos en el modelo de dominio. Lanza ValidationError si un valor viola sus
    reglas (p. ej. un 0.05 por un 5 %): el dato no se adivina, la extracción cuenta como fallida."""
    faltantes = list(datos.campos_faltantes)
    if experiencia is None:
        faltantes.append(
            CampoFaltante(campo="experiencia_exigida", motivo=f"No se pudo extraer ({error_experiencia}).")
        )
    return RequisitosLicitacion(
        licitacion_id=licitacion_id,
        objeto=datos.objeto,
        organismo=datos.organismo,
        numero_proceso=datos.numero_proceso,
        monto_estimado_ars=datos.monto_estimado_ars,
        garantia_oferta_pct=datos.garantia_oferta_pct,
        garantia_cumplimiento_pct=datos.garantia_cumplimiento_pct,
        plazos=Plazos(
            fecha_limite_consultas=datos.fecha_limite_consultas,
            fecha_apertura=datos.fecha_apertura,
            mantenimiento_oferta_dias=datos.mantenimiento_oferta_dias,
        ),
        experiencia_exigida=[
            RequisitoExperiencia.model_validate(e.model_dump())
            for e in (experiencia.experiencia_exigida if experiencia else [])
        ],
        documentacion_requerida=datos.documentacion_requerida,
        criterios_evaluacion=datos.criterios_evaluacion,
        penalidades=datos.penalidades,
        provincia_ejecucion=datos.provincia_ejecucion,
        citas=_citas_validas([*datos.citas, *(experiencia.citas if experiencia else [])]),
        campos_faltantes=faltantes,
    )


async def extraer_requisitos(
    llm: Any, licitacion_id: str, cuerpo: str, settings: Settings
) -> tuple[RequisitosLicitacion | None, str | None]:
    """Los dos pedidos en paralelo. Sin los datos generales no hay requisitos; sin la
    experiencia sí, con el faltante explicado."""

    def mensajes(prompt: str) -> list[BaseMessage]:
        return [SystemMessage(content=prompt), HumanMessage(content=cuerpo)]

    (datos, error), (experiencia, error_exp) = await asyncio.gather(
        extraer(llm, DatosPliego, mensajes(EXTRACTION_PROMPT), settings),
        extraer(llm, ExperienciaPliego, mensajes(EXPERIENCIA_PROMPT), settings),
    )
    if datos is None:
        return None, error
    try:
        return componer_requisitos(licitacion_id, datos, experiencia, error_exp), None
    except ValidationError as exc:
        return None, f"ValidationError: {str(exc)[:300]}"


# Campo -> unidad que debe acompañar al número en el texto (None = basta con que figure).
CAMPOS_NUMERICOS: dict[str, str | None] = {
    "monto_estimado_ars": None,
    "garantia_oferta_pct": UNIDAD_PORCENTAJE,
    "garantia_cumplimiento_pct": UNIDAD_PORCENTAJE,
}


def verificar_requisitos(
    req: RequisitosLicitacion, paginas: Mapping[tuple[str, int], str], licitacion_id: str
) -> tuple[RequisitosLicitacion, list[str]]:
    """Contrasta lo extraído con el texto leído. Devuelve (requisitos verificados, notas)."""
    notas: list[str] = []
    texto = " ".join(paginas.values())
    datos = req.model_dump()
    datos["licitacion_id"] = licitacion_id
    faltantes = [CampoFaltante.model_validate(c) for c in datos.pop("campos_faltantes")]

    citas = [c for c in req.citas if cita_verificada(c.texto, paginas.get((c.doc_id, c.page)))]
    if len(citas) < len(req.citas):
        notas.append(f"{len(req.citas) - len(citas)} cita(s) descartadas: no figuran en la página indicada.")
    datos["citas"] = [c.model_dump() for c in citas]

    def anular(campo: str, valor: object, contenedor: dict[str, Any], clave: str) -> None:
        contenedor[clave] = None
        faltantes.append(
            CampoFaltante(campo=campo, motivo=f"El valor extraído ({valor}) no figura en el texto consultado.")
        )
        notas.append(f"{campo}={valor} no verificado: se anuló.")

    for campo, unidad in CAMPOS_NUMERICOS.items():
        valor = datos.get(campo)
        if valor is not None and not numero_presente(float(valor), texto, unidad=unidad):
            anular(campo, valor, datos, campo)
    plazos = datos["plazos"]
    if plazos.get("mantenimiento_oferta_dias") is not None and not numero_presente(
        plazos["mantenimiento_oferta_dias"], texto, unidad=UNIDAD_DIAS
    ):
        anular(
            "plazos.mantenimiento_oferta_dias", plazos["mantenimiento_oferta_dias"], plazos, "mantenimiento_oferta_dias"
        )
    for clave in ("fecha_limite_consultas", "fecha_apertura"):
        if plazos.get(clave) is not None and not fecha_presente(plazos[clave], texto):
            anular(f"plazos.{clave}", plazos[clave], plazos, clave)

    datos["campos_faltantes"] = [f.model_dump() for f in faltantes]
    return RequisitosLicitacion.model_validate(datos), notas


def valores_portal(meta: PliegoMetadata) -> dict[str, str]:
    """Los valores del portal tal cual quedan en DatoPortal.valor. La fecha en ISO y los montos con
    dos decimales: el validador vuelve a calcularlos desde el CSV y exige igualdad EXACTA."""
    valores: dict[str, str] = {}
    if meta.fecha_apertura:
        valores["fecha_apertura"] = meta.fecha_apertura.isoformat()
    if meta.monto_estimado is not None:
        valores["monto_estimado_ars"] = f"{meta.monto_estimado:.2f}"
    if meta.monto_adjudicado:
        valores["monto_adjudicado"] = meta.monto_adjudicado
    return valores


def aplicar_portal(
    req: RequisitosLicitacion, meta: PliegoMetadata | None
) -> tuple[RequisitosLicitacion, list[str], list[str]]:
    """Completa con el portal COMPR.AR lo que el pliego no trae. Devuelve (requisitos, conflictos, notas).

    Precedencia (ADR 0010): texto del pliego > portal > LLM.
    - Si el pliego trae el dato y el portal dice otra cosa, manda el pliego y el conflicto se registra.
    - Si el pliego no lo trae, se usa el del portal, con su cita propia [COMPR.AR <proceso> (metadata.csv)].
    - El monto ADJUDICADO nunca reemplaza al estimado: va solo como referencia histórica.
    """
    if meta is None or not meta.numero_proceso:
        return req, [], []
    valores = valores_portal(meta)
    datos: list[DatoPortal] = []
    conflictos: list[str] = []
    notas: list[str] = []
    plazos = req.plazos
    faltantes = list(req.campos_faltantes)
    cambios: dict[str, Any] = {}

    def usar(campo: str, nombres_faltante: tuple[str, ...]) -> None:
        datos.append(DatoPortal(campo=campo, valor=valores[campo], numero_proceso=meta.numero_proceso))  # type: ignore[arg-type]
        faltantes[:] = [f for f in faltantes if f.campo not in nombres_faltante]
        notas.append(f"{campo} tomado del portal COMPR.AR ({valores[campo]}): el pliego no lo trae.")

    if "fecha_apertura" in valores:
        portal = meta.fecha_apertura
        if plazos.fecha_apertura is None:
            cambios["plazos"] = plazos.model_copy(update={"fecha_apertura": portal})
            usar("fecha_apertura", ("plazos.fecha_apertura", "fecha_apertura"))
        elif plazos.fecha_apertura != portal:
            conflictos.append(
                f"fecha_apertura: el pliego dice {plazos.fecha_apertura.isoformat()} y el portal "
                f"{valores['fecha_apertura']}; manda el pliego."
            )
    if "monto_estimado_ars" in valores:
        if req.monto_estimado_ars is None:
            cambios["monto_estimado_ars"] = meta.monto_estimado
            usar("monto_estimado_ars", ("monto_estimado_ars",))
        elif abs(req.monto_estimado_ars - float(valores["monto_estimado_ars"])) > 0.005:
            conflictos.append(
                f"monto_estimado_ars: el pliego dice {req.monto_estimado_ars:.2f} y el portal "
                f"{valores['monto_estimado_ars']}; manda el pliego."
            )
    if "monto_adjudicado" in valores:
        datos.append(
            DatoPortal(campo="monto_adjudicado", valor=valores["monto_adjudicado"], numero_proceso=meta.numero_proceso)
        )
    if not datos:
        return req, conflictos, notas
    cambios |= {"datos_portal": [*req.datos_portal, *datos], "campos_faltantes": faltantes}
    return req.model_copy(update=cambios), conflictos, notas


def pista_metadata(meta: PliegoMetadata | None) -> str:
    """Datos de COMPR.AR del metadata.csv: orientan la búsqueda, pero NO son el texto del pliego."""
    if meta is None:
        return ""
    campos = {
        "organismo": meta.organismo,
        "numero_proceso": meta.numero_proceso,
        "objeto": meta.objeto,
        "fecha_apertura (COMPR.AR)": meta.fecha_apertura,
        "garantia_oferta_pct (COMPR.AR)": meta.garantia_oferta_pct,
        "garantia_cumplimiento_pct (COMPR.AR)": meta.garantia_cumplimiento_pct,
    }
    lineas = [f"- {k}: {v}" for k, v in campos.items() if v not in (None, "")]
    return (
        ("DATOS DE COMPR.AR (orientativos: verificá cada uno en el texto del pliego):\n" + "\n".join(lineas))
        if lineas
        else ""
    )


def crear_nodo_requirements(
    llm: Any, toolkit: SearchToolkit | None, pliegos: Mapping[str, PliegoMetadata], settings: Settings
) -> Nodo:
    async def requirements(state: dict[str, Any]) -> dict[str, Any]:
        if toolkit is None:
            raise RuntimeError("El agente de requisitos necesita las herramientas de búsqueda (SearchToolkit).")
        t, paso = turno(state), state.get("step_count", 0)
        t0 = agente_iniciado("requirements", state.get("current_instruction"))
        lid = licitacion_objetivo(state)
        if lid is None:
            resumen = "No hay una licitación identificada: falta el licitacion_id o un hallazgo de un único pliego."
            agente_terminado("requirements", t0, resumen)
            return {
                "contributions": [
                    Contribution(agent="requirements", turn=t, step=paso, summary=resumen, data={"sin_objetivo": True})
                ]
            }

        contexto = "\n\n".join(p for p in (context_for(state, "requirements"), pista_metadata(pliegos.get(lid))) if p)
        ejecucion = await ejecutar_react(
            "requirements", llm, toolkit.tools_de_requisitos(lid), SYSTEM_PROMPT, contexto, settings.max_agent_steps
        )
        extraido, error = (None, None)
        if ejecucion.observaciones:
            cuerpo = f"{contexto}\n\nlicitacion_id: {lid}\n\nRESULTADOS DE HERRAMIENTAS:\n"
            extraido, error = await extraer_requisitos(llm, lid, cuerpo + observaciones_como_texto(ejecucion), settings)

        salida: dict[str, Any] = {"sources": fuentes_observadas(ejecucion, t)}
        notas: list[str] = []
        if extraido is None:
            resumen = f"No se pudieron extraer los requisitos de {lid} ({error or 'sin resultados de herramientas'})."
            datos: dict[str, Any] = {"licitacion_id": lid, "error": error or "sin_observaciones"}
            citas: list[str] = []
        else:
            requisitos, notas = verificar_requisitos(extraido, paginas_observadas(ejecucion), lid)
            # DESPUÉS de verificar contra el pliego: el portal solo completa lo que el pliego no trae.
            requisitos, conflictos, notas_portal = aplicar_portal(requisitos, pliegos.get(lid))
            notas += notas_portal
            salida["requirements"] = [requisitos]
            faltan = [c.campo for c in requisitos.campos_faltantes]
            resumen = (
                f"Requisitos de {lid}: {len(requisitos.citas)} cita(s) verificadas; "
                f"faltan {len(faltan)} campo(s){': ' + ', '.join(faltan) if faltan else ''}."
            )
            datos = {
                "licitacion_id": lid,
                "campos_faltantes": faltan,
                "notas": notas,
                "garantia_oferta_pct": requisitos.garantia_oferta_pct,
                "monto_estimado_ars": requisitos.monto_estimado_ars,
                "datos_portal": [d.model_dump() for d in requisitos.datos_portal],
                # Conflictos pliego vs. portal: quedan registrados aunque gane el pliego.
                "conflictos_portal": conflictos,
            }
            citas = sorted({c.etiqueta for c in requisitos.citas} | {d.etiqueta for d in requisitos.datos_portal})
        datos |= {
            "herramientas": ejecucion.herramientas_usadas,
            "pasos_llm": ejecucion.pasos,
            "cortado": ejecucion.cortado,
        }
        salida["contributions"] = [
            Contribution(agent="requirements", turn=t, step=paso, summary=resumen, data=datos, sources=citas)
        ]
        salida["messages"] = [AIMessage(content=f"[requirements] {resumen}", name="requirements")]
        agente_terminado("requirements", t0, resumen)
        return salida

    return requirements
