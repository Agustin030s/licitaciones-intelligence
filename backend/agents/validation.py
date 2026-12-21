"""Validación de la respuesta final, ANTES de terminar.

Dos capas:
1. Reglas en código (gratis, rápidas y sin opinión):
   - cada cita [doc_id p.N] corresponde a una página que una herramienta devolvió;
   - cada cifra existe en los cálculos, los requisitos, el informe o una cita textual;
   - sin contradicciones: la recomendación escrita coincide con la del informe, y
     los cálculos usan los mismos datos que los requisitos vigentes;
   - datos del portal COMPR.AR: cada valor citado [COMPR.AR <proceso> (metadata.csv)] coincide
     EXACTAMENTE con metadata.csv, el monto adjudicado va rotulado como referencia histórica, y
     un proceso cerrado se informa como "análisis retrospectivo" (ADR 0010).
2. Juez LLM (Haiku), solo si pasan las reglas: rúbrica de 1 a 5 en completitud,
   grounding y claridad. No se gasta un LLM en algo ya rechazado.

El reporte indica QUÉ agente debe refinar. Si hay varios problemas se corrige
primero lo que está "más arriba" en la cadena: sin buenos datos no hay buen
cálculo, y sin buen cálculo no hay buena respuesta.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Mapping
from typing import Any, Literal

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from pydantic import BaseModel, Field

from backend.core.config import Settings
from backend.core.llm import structured
from backend.domain.company import normalizar
from backend.domain.licitacion import DatoPortal, extraer_citas, iter_citas_portal
from backend.rag.models import PliegoMetadata

from .base import Nodo, agente_iniciado, agente_terminado
from .numbers import coincide, numeros_en
from .requirements_agent import valores_portal
from .state import (
    AgentName,
    Contribution,
    ValidationReport,
    calculos_de,
    etiquetas_disponibles,
    hallazgos,
    informe_vigente,
    licitacion_objetivo,
    requisitos_vigentes,
    turno,
)

logger = logging.getLogger(__name__)

PRIORIDAD: dict[str, int] = {"research": 0, "requirements": 1, "eligibility": 2, "synthesizer": 3}
CRITERIOS = ("completitud", "grounding", "claridad")

_RE_CITA = re.compile(r"\[[a-z0-9][a-z0-9_\-]{1,79} p\.\d{1,4}\]")
_RE_CORCHETES = re.compile(r"\[[^\[\]]*\]")
# Referencias que contienen números pero no son cifras: normas, artículos, fechas, procesos, expedientes.
_RE_NO_CIFRAS = [
    re.compile(r"\b\d{1,5}/\d{2,4}\b"),  # 1030/2016, 1030/16
    re.compile(
        r"\b(?:art(?:[íi]culo)?s?\.?|inc(?:iso)?\.?|cl[áa]usula|anexo|cap[íi]tulo|t[íi]tulo)\s*\d+[°º]?(?:\s*(?:y|,)\s*\d+)*",
        re.I,
    ),
    re.compile(r"\b\d{1,2}[/-]\d{1,2}[/-]\d{2,4}\b"),  # fechas
    re.compile(r"\b\d{4}-\d{2}-\d{2}\b"),
    re.compile(r"\b\d+-\d+-[A-Z]+\d*\b"),  # número de proceso: 101-0006-LPR26
    re.compile(r"\bEX-\S+", re.I),
]
_RE_RECOMENDACION = re.compile(r"\b(PRESENTARSE_CON_RIESGOS|NO_PRESENTARSE|PRESENTARSE)\b")


def answer_id(texto: str | None) -> str:
    # Huella para comparar respuestas, no seguridad: sha256 igual, para no dejar sha1 en el código.
    return hashlib.sha256((texto or "").encode("utf-8")).hexdigest()[:12]


def _ignorable(valores: set[float]) -> bool:
    """Enteros chicos (ordinales, viñetas, "3 antecedentes") y años no se exigen trazables."""
    return all(v.is_integer() and (0 <= v <= 12 or 1900 <= v <= 2100) for v in valores)


def numeros_permitidos(state: Mapping[str, Any]) -> list[float]:
    """Cifras con respaldo: cálculos, requisitos, informe (generado por código) y citas textuales."""
    lid = licitacion_objetivo(state)
    numeros: list[float] = []
    textos: list[str] = []
    for c in calculos_de(state, lid):
        numeros.append(c.valor)
        numeros += [v for v in c.entradas.values() if isinstance(v, int | float)]
        textos += [str(v) for v in c.entradas.values() if isinstance(v, str)]
    req = requisitos_vigentes(state, lid)
    if req:
        datos = req.model_dump(mode="json", exclude={"citas", "campos_faltantes"})
        textos.append(json.dumps(datos, ensure_ascii=False))
        textos += [c.texto for c in req.citas]
    informe = informe_vigente(state, lid)
    if informe:
        numeros.append(float(informe.puntaje))
        textos += [x for e in informe.evaluaciones for x in (e.evidencia, e.brecha or "")]
        textos += [*informe.brechas, *informe.riesgos]
    textos += [f.quote for f in hallazgos(state)]
    if req:
        textos += [d.valor for d in req.datos_portal]
    for t in textos:
        for _, lecturas in numeros_en(t):
            numeros += list(lecturas)
    return numeros


def _limpiar_para_cifras(respuesta: str) -> str:
    limpio = _RE_CORCHETES.sub(" ", respuesta)
    for patron in _RE_NO_CIFRAS:
        limpio = patron.sub(" ", limpio)
    return re.sub(r"^\s*\d+[.)]\s", " ", limpio, flags=re.M)  # marcadores de listas numeradas


def reglas_deterministas(state: Mapping[str, Any]) -> list[tuple[AgentName, str]]:
    """Devuelve [(agente_responsable, problema)]."""
    respuesta = state.get("final_answer") or ""
    if not respuesta.strip():
        return [("synthesizer", "La respuesta final está vacía.")]
    problemas: list[tuple[AgentName, str]] = []
    lid = licitacion_objetivo(state)
    req = requisitos_vigentes(state, lid)
    informe = informe_vigente(state, lid)

    # 1) Citas: formato y existencia entre las páginas recuperadas.
    disponibles = etiquetas_disponibles(state)
    citas = [f"[{d} p.{p}]" for d, p in extraer_citas(respuesta)]
    inventadas = sorted({c for c in citas if c not in disponibles})
    if inventadas:
        problemas.append(
            ("synthesizer", f"Citas a páginas que ninguna herramienta devolvió: {', '.join(inventadas[:6])}.")
        )
    for bloque in _RE_CORCHETES.findall(respuesta):
        if "p." in bloque and not _RE_CITA.fullmatch(bloque):
            problemas.append(("synthesizer", f"Cita con formato inválido: {bloque}. Usá [doc_id p.N]."))
    hay_evidencia = bool(hallazgos(state) or (req and req.citas))
    if hay_evidencia and not citas:
        problemas.append(
            ("synthesizer", "La respuesta no cita ninguna fuente aunque hay hallazgos o requisitos con cita.")
        )

    # 2) Cifras trazables.
    permitidos = numeros_permitidos(state)
    sueltos = sorted(
        {
            tok
            for tok, lecturas in numeros_en(_limpiar_para_cifras(respuesta))
            if not _ignorable(lecturas) and not coincide(lecturas, permitidos)
        }
    )
    if sueltos:
        problemas.append(
            (
                "synthesizer",
                f"Cifras sin respaldo en cálculos, requisitos ni citas: {', '.join(sueltos[:8])}. "
                "Usá solo valores calculados o citados.",
            )
        )

    # 3) Contradicciones.
    mencionadas = set(_RE_RECOMENDACION.findall(respuesta))
    if mencionadas and informe is None:
        # Con requisitos, falta correr la elegibilidad; sin ellos, el sintetizador inventó la recomendación.
        if req is not None:
            problemas.append(("eligibility", "La respuesta da una recomendación pero no hay informe de elegibilidad."))
        else:
            problemas.append(
                (
                    "synthesizer",
                    "La respuesta da una recomendación sin informe de elegibilidad: no recomiendes sin evaluar.",
                )
            )
    elif informe and mencionadas and mencionadas != {informe.recomendacion.value}:
        problemas.append(
            (
                "synthesizer",
                f"La respuesta recomienda {', '.join(sorted(mencionadas))} pero el informe "
                f"dice {informe.recomendacion.value}.",
            )
        )
    if req:
        for c in calculos_de(state, lid):
            concepto = {
                "garantia_oferta_ars": req.garantia_oferta_pct,
                "garantia_cumplimiento_ars": req.garantia_cumplimiento_pct,
            }.get(c.nombre)
            pct = c.entradas.get("porcentaje")
            if concepto is not None and isinstance(pct, int | float) and not coincide({float(pct)}, [concepto]):
                problemas.append(
                    (
                        "eligibility",
                        f"{c.nombre} se calculó con {pct} % pero el pliego dice {concepto} %: "
                        "recalcular (el texto del documento manda).",
                    )
                )
    return problemas


# ---------------------------------------------------------------------------
# Datos del portal COMPR.AR y procesos cerrados
# ---------------------------------------------------------------------------
_MESES = {
    m: i
    for i, m in enumerate(
        [
            "enero",
            "febrero",
            "marzo",
            "abril",
            "mayo",
            "junio",
            "julio",
            "agosto",
            "septiembre",
            "octubre",
            "noviembre",
            "diciembre",
        ],
        1,
    )
}
_RE_FECHA_ISO = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_RE_FECHA_DMY = re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b")
# Sobre texto normalizado (NFKC): "1º" llega como "1o".
_RE_FECHA_LARGA = re.compile(r"\b(\d{1,2})(?:o|°)? de (" + "|".join(_MESES) + r") de(?:l)? (\d{4})\b")
# Fin de la oración anterior: punto/punto y coma/salto seguido de espacio (no el de "COMPR.AR").
_RE_FIN_ORACION = re.compile(r"(?:[.;:](?=\s)|\n)")
EXACTO = 0.005  # "coincide exactamente": al centavo


def fechas_en(texto: str) -> set[str]:
    """Fechas ISO de un texto escrito como 2026-09-03, 03/09/2026 o "3 de septiembre de 2026"."""
    fechas = {f"{a}-{m}-{d}" for a, m, d in _RE_FECHA_ISO.findall(texto)}
    fechas |= {f"{a}-{int(m):02d}-{int(d):02d}" for d, m, a in _RE_FECHA_DMY.findall(texto)}
    plano = normalizar(texto)
    fechas |= {f"{a}-{_MESES[m]:02d}-{int(d):02d}" for d, m, a in _RE_FECHA_LARGA.findall(plano)}
    return fechas


def _montos(texto: str) -> list[set[float]]:
    """Lecturas de los montos (>= 1.000) de un texto, sin las fechas."""
    limpio = _RE_FECHA_LARGA.sub(" ", _RE_FECHA_DMY.sub(" ", _RE_FECHA_ISO.sub(" ", normalizar(texto))))
    return [lect for _, lect in numeros_en(limpio) if any(v >= 1000 for v in lect)]


def _exacto(lecturas: set[float], valores: list[float]) -> bool:
    return any(abs(v - p) <= EXACTO for v in lecturas for p in valores)


def _oracion_previa(texto: str, hasta: int) -> str:
    """El tramo que respalda una cita: desde el fin de la oración anterior o la cita anterior
    (lo que esté más cerca) hasta la cita. Lo que va antes ya tiene su propia fuente."""
    fin_oracion = max((m.end() for m in _RE_FIN_ORACION.finditer(texto, 0, hasta)), default=0)
    cita_previa = texto.rfind("]", 0, hasta) + 1
    return texto[max(fin_oracion, cita_previa) : hasta]


def reglas_portal(state: Mapping[str, Any], pliegos: Mapping[str, PliegoMetadata]) -> list[tuple[AgentName, str]]:
    respuesta = state.get("final_answer") or ""
    lid = licitacion_objetivo(state)
    req = requisitos_vigentes(state, lid)
    informe = informe_vigente(state, lid)
    problemas: list[tuple[AgentName, str]] = []
    datos: list[DatoPortal] = list(req.datos_portal) if req else []

    # 1) El dato guardado es idéntico a la celda del CSV (nadie lo "corrigió" en el camino).
    meta = pliegos.get(lid) if lid else None
    esperados = valores_portal(meta) if meta else {}
    for d in datos:
        if meta is None or d.numero_proceso != meta.numero_proceso or esperados.get(d.campo) != d.valor:
            problemas.append(
                (
                    "requirements",
                    f"El dato del portal {d.campo}={d.valor} no coincide con metadata.csv "
                    f"({esperados.get(d.campo, 'sin valor')}).",
                )
            )

    # 2) Cada cita al portal acompaña un valor del portal, y ese valor es el del CSV.
    por_proceso: dict[str, list[DatoPortal]] = {}
    for d in datos:
        por_proceso.setdefault(d.numero_proceso, []).append(d)
    for posicion, proceso in iter_citas_portal(respuesta):
        propios = por_proceso.get(proceso)
        if not propios:
            problemas.append(("synthesizer", f"Cita al portal sin datos del portal para el proceso {proceso}."))
            continue
        oracion = _oracion_previa(respuesta, posicion)
        fechas_portal = {d.valor for d in propios if d.campo == "fecha_apertura"}
        montos_portal = [v for d in propios if d.campo != "fecha_apertura" for lect in _montos(d.valor) for v in lect]
        # La fecha de referencia del análisis puede acompañar a la de apertura ("7 días antes de ...").
        fechas = fechas_en(oracion) - {state.get("as_of_date")}
        montos = _montos(oracion)
        distintas = sorted(fechas - fechas_portal)
        montos_distintos = [m for m in montos if not _exacto(m, montos_portal)]
        if distintas or montos_distintos:
            problemas.append(
                (
                    "synthesizer",
                    f"El valor citado al portal ({', '.join(distintas) or 'monto'}) no coincide con "
                    f"metadata.csv ({', '.join(sorted(fechas_portal)) or 'sin fecha'}). Copialo exacto.",
                )
            )
        elif not (fechas & fechas_portal) and not montos:
            problemas.append(("synthesizer", f"La cita {propios[0].etiqueta} no acompaña ningún valor del portal."))

    # 3) El monto adjudicado nunca pasa por estimado: si aparece, va con su rótulo.
    plano = normalizar(respuesta)
    for d in datos:
        if d.campo != "monto_adjudicado":
            continue
        adjudicados = [v for lect in _montos(d.valor) for v in lect]
        if any(_exacto(m, adjudicados) for m in _montos(respuesta)) and normalizar(d.rotulo) not in plano:
            problemas.append(
                (
                    "synthesizer",
                    f'El monto adjudicado {d.valor} aparece sin el rótulo "{d.rotulo}": no es el monto estimado.',
                )
            )

    # 4) Proceso cerrado respecto de la fecha de referencia: se dice explícitamente.
    if informe and informe.proceso_cerrado and "analisis retrospectivo" not in plano:
        problemas.append(
            (
                "synthesizer",
                "El proceso ya cerró (la apertura es anterior a la fecha de referencia): decí "
                '"proceso cerrado: análisis retrospectivo" y no lo presentes como un incumplimiento.',
            )
        )
    return problemas


# ---------------------------------------------------------------------------
# Juez LLM
# ---------------------------------------------------------------------------
class JuicioLLM(BaseModel):
    completitud: int = Field(description="1 a 5: ¿responde TODAS las partes de la consulta?")
    grounding: int = Field(description="1 a 5: ¿cada dato se apoya en los artefactos?")
    claridad: int = Field(description="1 a 5: ¿clara, breve y accionable para el equipo comercial?")
    issues: list[str]
    agent_to_refine: Literal["research", "requirements", "eligibility", "synthesizer", "ninguno"]
    feedback: str = Field(description="Qué corregir, concreto y accionable. Vacío si está bien.")


PROMPT_JUEZ = """Sos un revisor estricto. Evaluá la RESPUESTA a la CONSULTA usando SOLO los ARTEFACTOS como
verdad (hallazgos con cita, requisitos del pliego, informe de elegibilidad y cálculos). Puntuá de 1 a 5
(5 = excelente, 3 = aceptable, 1 = inaceptable):
- completitud: ¿responde todas las partes de la consulta? Si un dato no existe en los artefactos, una
  respuesta que lo dice claramente es COMPLETA.
- grounding (el que más pesa): 5 = cada hecho está en los artefactos; 4 = todo respaldado, con
  diferencias de forma (redondeo, sinónimos); 3 = al menos un hecho no está o se tergiversa;
  1-2 = datos inventados o que contradicen los artefactos. Los cálculos son la VERDAD: no rehagas cuentas.
- claridad: ¿se entiende rápido y dice qué hacer?
agent_to_refine: "research" si faltan datos de los documentos, "requirements" si los requisitos están
mal o incompletos, "eligibility" si la evaluación o los cálculos están mal, "synthesizer" si el problema
es la redacción o las citas, "ninguno" si está bien. Si grounding < 5, copiá en issues el hecho sin respaldo.
Los datos del portal COMPR.AR (requisitos.datos_portal, citados como [COMPR.AR <proceso> (metadata.csv)]) son
una fuente válida; el monto adjudicado es solo una referencia histórica, nunca el monto estimado."""


def umbrales(settings: Settings) -> dict[str, int]:
    """Grounding es el más exigente (nunca menor que el umbral general)."""
    u = dict.fromkeys(CRITERIOS, settings.min_judge_score)
    u["grounding"] = max(settings.min_judge_score, settings.min_grounding_score)
    return u


def _artefactos_json(state: Mapping[str, Any]) -> str:
    lid = licitacion_objetivo(state)
    req, informe = requisitos_vigentes(state, lid), informe_vigente(state, lid)
    return json.dumps(
        {
            "hallazgos": [f.model_dump(mode="json") for f in hallazgos(state)],
            "requisitos": req.model_dump(mode="json", exclude_none=True) if req else None,
            "elegibilidad": informe.model_dump(mode="json") if informe else None,
            "calculos": [c.model_dump(mode="json") for c in calculos_de(state, lid)],
        },
        ensure_ascii=False,
    )


async def juzgar(llm: Any, settings: Settings, state: Mapping[str, Any]) -> JuicioLLM | None:
    try:
        juicio: JuicioLLM = await structured(llm, JuicioLLM, settings).ainvoke(
            [
                SystemMessage(content=PROMPT_JUEZ),
                HumanMessage(
                    content=f"CONSULTA:\n{state.get('task')}\n\nRESPUESTA:\n{state.get('final_answer')}\n\n"
                    f"ARTEFACTOS:\n{_artefactos_json(state)}"
                ),
            ]
        )
    except Exception as exc:  # el juez es una capa extra: si falla, deciden las reglas
        logger.warning("El juez LLM falló (%s); se valida solo con reglas.", type(exc).__name__)
        return None
    for criterio in CRITERIOS:
        setattr(juicio, criterio, min(5, max(1, getattr(juicio, criterio))))
    return juicio


def crear_nodo_validation(llm: Any, settings: Settings, pliegos: Mapping[str, PliegoMetadata] | None = None) -> Nodo:
    pliegos = pliegos or {}

    async def validation(state: dict[str, Any]) -> dict[str, Any]:
        t, paso = turno(state), state.get("step_count", 0)
        t0 = agente_iniciado("validation")
        problemas = reglas_deterministas(state) + reglas_portal(state, pliegos)
        juicio = None if problemas else await juzgar(llm, settings, state)
        scores: dict[str, int] = {}
        if juicio:
            scores = {c: getattr(juicio, c) for c in CRITERIOS}
            bajos = [f"{c} {scores[c]} < {u}" for c, u in umbrales(settings).items() if scores[c] < u]
            if bajos:
                destino: AgentName = "synthesizer" if juicio.agent_to_refine == "ninguno" else juicio.agent_to_refine
                problemas += [(destino, f"Juez: {'; '.join(bajos)}.")]
                problemas += [(destino, i) for i in juicio.issues]

        aprobada = not problemas
        agente = None if aprobada else min((a for a, _ in problemas), key=lambda a: PRIORIDAD[a])
        issues = [p for _, p in problemas]
        feedback = "" if aprobada else " ".join(p for a, p in problemas if a == agente)
        if juicio and juicio.feedback and not aprobada:
            feedback = f"{feedback} {juicio.feedback}".strip()
        reporte = ValidationReport(
            passed=aprobada,
            turn=t,
            scores=scores,
            issues=issues,
            agent_to_refine=agente,
            feedback=feedback,
            answer_id=answer_id(state.get("final_answer")),
        )
        resumen = (
            ("Respuesta aprobada" + (f" (juez: {scores})" if scores else " (sin juez)"))
            if aprobada
            else f"Rechazada: {len(issues)} problema(s); refinar {agente}."
        )
        agente_terminado("validation", t0, resumen)
        return {
            "validation": reporte,
            "contributions": [
                Contribution(
                    agent="validation", turn=t, step=paso, summary=resumen, data=reporte.model_dump(mode="json")
                )
            ],
            "messages": [AIMessage(content=f"[validation] {resumen}", name="validation")],
        }

    return validation
