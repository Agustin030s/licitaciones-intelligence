"""Artefactos del análisis de una licitación: citas, requisitos, cálculos y elegibilidad.

Dos familias de modelos con reglas distintas:
- Los que EXTRAE un LLM (`RequisitosLicitacion` y sus partes) usan tipos simples
  (float, str, date) y NINGUNA restricción numérica en el schema, porque la salida
  estructurada de Claude (json_schema) no las admite. Se acotan en validadores.
- Los que CALCULA el código (`Calculo`, `InformeElegibilidad`) pueden ser estrictos.
"""

from __future__ import annotations

import re
from datetime import date
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

DOC_ID_PATTERN = r"^[a-z0-9][a-z0-9_\-]{1,79}$"
_CITA_RE = re.compile(r"\[([a-z0-9][a-z0-9_\-]{1,79}) p\.(\d{1,4})\]")


class Cita(BaseModel):
    """Una referencia verificable a una página de un documento indexado."""

    model_config = ConfigDict(frozen=True)

    doc_id: str = Field(pattern=DOC_ID_PATTERN, description="ID del documento, p. ej. 'pliego-anses-2026-001'.")
    page: int = Field(description="Número de página (desde 1).")
    texto: str = Field(description="Fragmento COPIADO LITERALMENTE del documento.")

    @field_validator("page")
    @classmethod
    def _pagina_positiva(cls, v: int) -> int:
        if v < 1:
            raise ValueError("page empieza en 1.")
        return v

    @property
    def etiqueta(self) -> str:
        """Formato de cita en la respuesta final: [doc_id p.N]."""
        return f"[{self.doc_id} p.{self.page}]"


def extraer_citas(texto: str) -> list[tuple[str, int]]:
    """Encuentra todas las citas `[doc_id p.N]` de un texto (las usa el validador)."""
    return [(doc, int(pag)) for doc, pag in _CITA_RE.findall(texto)]


# ---------------------------------------------------------------------------
# Datos del portal COMPR.AR (metadata.csv): segunda fuente citable
# ---------------------------------------------------------------------------
# Precedencia (ADR 0010): texto del pliego > datos del portal > texto del LLM.
CampoPortal = Literal["fecha_apertura", "monto_estimado_ars", "monto_adjudicado"]
ROTULO_PORTAL: dict[str, str] = {
    "fecha_apertura": "fecha de apertura (portal COMPR.AR)",
    "monto_estimado_ars": "monto estimado (portal COMPR.AR)",
    # NUNCA se presenta como monto estimado: es lo que se adjudicó, una referencia histórica.
    "monto_adjudicado": "monto adjudicado (referencia histórica)",
}
_PORTAL_RE = re.compile(r"\[COMPR\.AR (\S+) \(metadata\.csv\)\]")


class DatoPortal(BaseModel):
    """Un dato copiado del portal oficial COMPR.AR (vía metadata.csv). Lo agrega el CÓDIGO,
    nunca el LLM: `valor` es el texto exacto de la celda, y el validador lo compara con el CSV."""

    model_config = ConfigDict(frozen=True)

    campo: CampoPortal
    valor: str = Field(description="Valor tal cual figura en metadata.csv.")
    numero_proceso: str = Field(description="Número de proceso de COMPR.AR, p. ej. '81-0014-LPU25'.")

    @property
    def etiqueta(self) -> str:
        """Formato de cita: [COMPR.AR 81-0014-LPU25 (metadata.csv)]."""
        return f"[COMPR.AR {self.numero_proceso} (metadata.csv)]"

    @property
    def rotulo(self) -> str:
        return ROTULO_PORTAL[self.campo]


def extraer_citas_portal(texto: str) -> list[str]:
    """Números de proceso de las citas `[COMPR.AR <proceso> (metadata.csv)]` de un texto."""
    return _PORTAL_RE.findall(texto)


def iter_citas_portal(texto: str) -> list[tuple[int, str]]:
    """(posición, proceso) de cada cita al portal: el validador mira la oración que la precede."""
    return [(m.start(), m.group(1)) for m in _PORTAL_RE.finditer(texto)]


# ---------------------------------------------------------------------------
# Requisitos extraídos del pliego (salida estructurada del LLM)
# ---------------------------------------------------------------------------
class CampoFaltante(BaseModel):
    campo: str = Field(description="Nombre del campo de RequisitosLicitacion que quedó en None.")
    motivo: str = Field(description="Por qué no se encontró (p. ej. 'el pliego remite a un anexo no publicado').")


class Plazos(BaseModel):
    fecha_limite_consultas: date | None = None
    fecha_apertura: date | None = None
    mantenimiento_oferta_dias: int | None = Field(
        default=None, description="Días corridos de mantenimiento de la oferta."
    )


class RequisitoExperiencia(BaseModel):
    descripcion: str
    rubro: str | None = None
    cantidad_minima_contratos: int | None = None
    monto_minimo_ars: float | None = Field(default=None, description="Monto mínimo de cada antecedente, en ARS.")
    anios_ventana: int | None = Field(default=None, description="Antigüedad máxima de los antecedentes, en años.")
    sector_publico: bool | None = None


class RequisitosLicitacion(BaseModel):
    """Requisitos estructurados de UN pliego. Los campos no encontrados quedan en None con su motivo."""

    licitacion_id: str = Field(pattern=DOC_ID_PATTERN)
    objeto: str | None = None
    organismo: str | None = None
    numero_proceso: str | None = None
    monto_estimado_ars: float | None = None
    garantia_oferta_pct: float | None = Field(
        default=None, description="Porcentaje sobre el monto de la oferta (ej. 5 = 5 %)."
    )
    garantia_cumplimiento_pct: float | None = Field(default=None, description="Porcentaje sobre el monto adjudicado.")
    plazos: Plazos = Field(default_factory=Plazos)
    experiencia_exigida: list[RequisitoExperiencia] = Field(default_factory=list)
    documentacion_requerida: list[str] = Field(default_factory=list)
    criterios_evaluacion: list[str] = Field(default_factory=list)
    penalidades: list[str] = Field(default_factory=list)
    provincia_ejecucion: str | None = None
    citas: list[Cita] = Field(default_factory=list, description="Una cita por cada dato extraído.")
    campos_faltantes: list[CampoFaltante] = Field(default_factory=list)
    # Datos tomados del portal COMPR.AR porque el pliego no los trae (o como referencia).
    datos_portal: list[DatoPortal] = Field(default_factory=list)

    @field_validator("garantia_oferta_pct", "garantia_cumplimiento_pct")
    @classmethod
    def _porcentaje(cls, v: float | None) -> float | None:
        # Un "0.05" casi siempre es un 5 % mal expresado: se rechaza en lugar de adivinar.
        if v is not None and not (0.1 <= v <= 100):
            raise ValueError("El porcentaje debe expresarse entre 0.1 y 100 (ej. 5 = 5 %).")
        return v

    @field_validator("monto_estimado_ars")
    @classmethod
    def _monto_positivo(cls, v: float | None) -> float | None:
        if v is not None and v <= 0:
            raise ValueError("El monto estimado debe ser positivo.")
        return v

    @model_validator(mode="after")
    def _faltantes_coherentes(self) -> RequisitosLicitacion:
        """Un campo no puede estar a la vez informado y declarado como faltante."""
        for faltante in self.campos_faltantes:
            if getattr(self, faltante.campo, None) not in (None, [], Plazos()):
                raise ValueError(f"'{faltante.campo}' tiene valor pero figura en campos_faltantes.")
        return self


# ---------------------------------------------------------------------------
# Cálculos (siempre hechos por herramientas en Python, nunca por el LLM)
# ---------------------------------------------------------------------------
class Calculo(BaseModel):
    nombre: str = Field(description="Ej. 'garantia_oferta_ars', 'dias_hasta_apertura'.")
    valor: float
    unidad: str = Field(description="Ej. 'ARS', 'días', 'ratio', '%'.")
    formula: str
    entradas: dict[str, float | str] = Field(default_factory=dict)
    licitacion_id: str | None = None
    citas: list[Cita] = Field(default_factory=list, description="De dónde salieron los datos de entrada.")


# ---------------------------------------------------------------------------
# Elegibilidad
# ---------------------------------------------------------------------------
class EstadoRequisito(StrEnum):
    CUMPLE = "cumple"
    NO_CUMPLE = "no_cumple"
    SIN_DATOS = "sin_datos"


class Recomendacion(StrEnum):
    PRESENTARSE = "PRESENTARSE"
    PRESENTARSE_CON_RIESGOS = "PRESENTARSE_CON_RIESGOS"
    NO_PRESENTARSE = "NO_PRESENTARSE"


class EvaluacionRequisito(BaseModel):
    requisito: str
    categoria: str = Field(description="experiencia | financiero | documental | tecnico | plazo | geografico")
    excluyente: bool = True
    estado: EstadoRequisito
    evidencia: str = Field(description="Dato del perfil o cálculo que respalda el estado.")
    brecha: str | None = None
    cita: Cita | None = None

    @model_validator(mode="after")
    def _brecha_si_no_cumple(self) -> EvaluacionRequisito:
        if self.estado is EstadoRequisito.NO_CUMPLE and not self.brecha:
            raise ValueError("Un requisito que no se cumple debe explicar la brecha.")
        return self


class InformeElegibilidad(BaseModel):
    licitacion_id: str = Field(pattern=DOC_ID_PATTERN)
    recomendacion: Recomendacion
    puntaje: int = Field(ge=0, le=100, description="0-100, calculado por código a partir de las evaluaciones.")
    evaluaciones: list[EvaluacionRequisito] = Field(min_length=1)
    brechas: list[str] = Field(default_factory=list)
    riesgos: list[str] = Field(default_factory=list)
    # Fecha "de hoy" del análisis (as_of_date del run, o la fecha real). Los plazos se miden contra ella.
    fecha_referencia: date | None = None
    # La apertura ya pasó respecto de la fecha de referencia: el análisis es RETROSPECTIVO y el plazo
    # vencido no cuenta como incumplimiento de la empresa (no entra en el puntaje ni en las brechas).
    proceso_cerrado: bool = False
    # Información para el humano que NO cambia la recomendación (a diferencia de `riesgos`).
    avisos: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _recomendacion_coherente(self) -> InformeElegibilidad:
        """Regla dura: si falla un requisito excluyente, nunca se recomienda presentarse sin más."""
        falla_excluyente = any(e.excluyente and e.estado is EstadoRequisito.NO_CUMPLE for e in self.evaluaciones)
        if falla_excluyente and self.recomendacion is Recomendacion.PRESENTARSE:
            raise ValueError("No se puede recomendar PRESENTARSE con un requisito excluyente incumplido.")
        return self
