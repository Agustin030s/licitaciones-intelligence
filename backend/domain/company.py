"""Perfil de la empresa oferente (ficticia): Andes Tecnología S.A.

Es la "verdad" contra la que el agente de elegibilidad cruza los requisitos de
cada pliego. Por eso se valida estrictamente al cargarlo: un perfil
inconsistente (un año futuro, un CUIT inválido o una provincia inexistente)
produciría recomendaciones falsas sin que nadie lo notara.
"""

from __future__ import annotations

import json
import re
import unicodedata
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# Las 24 jurisdicciones de Argentina (23 provincias + CABA), sin tildes y en minúsculas para comparar.
PROVINCIAS_AR: frozenset[str] = frozenset(
    {
        "buenos aires",
        "caba",
        "catamarca",
        "chaco",
        "chubut",
        "cordoba",
        "corrientes",
        "entre rios",
        "formosa",
        "jujuy",
        "la pampa",
        "la rioja",
        "mendoza",
        "misiones",
        "neuquen",
        "rio negro",
        "salta",
        "san juan",
        "san luis",
        "santa cruz",
        "santa fe",
        "santiago del estero",
        "tierra del fuego",
        "tucuman",
    }
)

MontoARS = Annotated[Decimal, Field(gt=0, max_digits=18, decimal_places=2, description="Monto en pesos argentinos.")]


def normalizar(texto: str) -> str:
    """Minúsculas, sin tildes y con espacios simples: para comparar nombres de forma robusta."""
    sin_tildes = unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode()
    return re.sub(r"\s+", " ", sin_tildes).strip().lower()


def cuit_valido(cuit: str) -> bool:
    """Valida el dígito verificador del CUIT (módulo 11 con los pesos oficiales de AFIP/ARCA)."""
    digitos = re.sub(r"\D", "", cuit)
    if len(digitos) != 11:
        return False
    pesos = (5, 4, 3, 2, 7, 6, 5, 4, 3, 2)
    resto = sum(int(d) * p for d, p in zip(digitos[:10], pesos, strict=True)) % 11
    verificador = 0 if resto == 0 else 11 - resto
    return verificador != 10 and verificador == int(digitos[10])


class _Base(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, frozen=True)


class Certificacion(_Base):
    nombre: str = Field(min_length=2, examples=["ISO 9001:2015"])
    emisor: str = Field(min_length=2)
    vigente_hasta: date

    def vigente_en(self, fecha: date) -> bool:
        return self.vigente_hasta >= fecha


class ProyectoExperiencia(_Base):
    """Un antecedente de contrato ejecutado: la base para comparar la experiencia exigida."""

    nombre: str = Field(min_length=3)
    organismo: str = Field(min_length=2)
    rubro: str = Field(min_length=2)
    anio: int = Field(ge=1990)
    monto_ars: MontoARS
    duracion_meses: int = Field(gt=0, le=240)
    sector_publico: bool = True
    descripcion: str = ""

    @field_validator("anio")
    @classmethod
    def _no_futuro(cls, v: int) -> int:
        if v > date.today().year:
            raise ValueError("El año de un antecedente no puede ser futuro.")
        return v


class FacturacionAnual(_Base):
    anio: int = Field(ge=1990)
    monto_ars: MontoARS


class CapacidadFinanciera(_Base):
    patrimonio_neto_ars: MontoARS
    activo_corriente_ars: MontoARS
    pasivo_corriente_ars: MontoARS
    # Capacidad económico-financiera disponible para nuevas contrataciones (si la empresa la calcula).
    capacidad_contratacion_ars: MontoARS | None = None

    @property
    def liquidez_corriente(self) -> Decimal:
        return (self.activo_corriente_ars / self.pasivo_corriente_ars).quantize(Decimal("0.01"))


class PersonalClave(_Base):
    rol: str = Field(min_length=2, examples=["Project Manager PMP"])
    cantidad: int = Field(ge=1)
    anios_experiencia_min: int = Field(ge=0, le=60)
    certificaciones: list[str] = Field(default_factory=list)


class PerfilEmpresa(_Base):
    """Perfil completo. FICTICIO: cualquier parecido con una empresa real es coincidencia."""

    razon_social: str = Field(min_length=3)
    cuit: str = Field(pattern=r"^\d{2}-\d{8}-\d$", examples=["30-71234567-1"])
    ficticia: bool = Field(default=True, description="Marca explícita de que los datos son de demostración.")
    inscripta_sipro: bool = Field(description="Inscripción en el Sistema de Información de Proveedores (SIPRO).")
    rubros: list[str] = Field(min_length=1)
    certificaciones: list[Certificacion] = Field(default_factory=list)
    experiencia: list[ProyectoExperiencia] = Field(min_length=1)
    facturacion_anual: list[FacturacionAnual] = Field(min_length=1)
    capacidad_financiera: CapacidadFinanciera
    personal_clave: list[PersonalClave] = Field(default_factory=list)
    provincias: list[str] = Field(min_length=1)

    @field_validator("cuit")
    @classmethod
    def _cuit(cls, v: str) -> str:
        if not cuit_valido(v):
            raise ValueError("CUIT con dígito verificador inválido.")
        return v

    @field_validator("provincias")
    @classmethod
    def _provincias(cls, v: list[str]) -> list[str]:
        desconocidas = [p for p in v if normalizar(p) not in PROVINCIAS_AR]
        if desconocidas:
            raise ValueError(f"Provincias desconocidas: {desconocidas}")
        return v

    @model_validator(mode="after")
    def _anios_unicos(self) -> PerfilEmpresa:
        anios = [f.anio for f in self.facturacion_anual]
        if len(anios) != len(set(anios)):
            raise ValueError("facturacion_anual tiene años repetidos.")
        return self

    # --- Consultas que usan las herramientas deterministas -------------------
    def facturacion_promedio(self, ultimos_anios: int = 3) -> Decimal:
        recientes = sorted(self.facturacion_anual, key=lambda f: f.anio, reverse=True)[:ultimos_anios]
        return (sum((f.monto_ars for f in recientes), Decimal(0)) / len(recientes)).quantize(Decimal("0.01"))

    def opera_en(self, provincia: str) -> bool:
        return normalizar(provincia) in {normalizar(p) for p in self.provincias}

    def certificaciones_vigentes(self, fecha: date | None = None) -> list[Certificacion]:
        fecha = fecha or date.today()
        return [c for c in self.certificaciones if c.vigente_en(fecha)]


def load_company_profile(path: Path) -> PerfilEmpresa:
    """Carga y valida el perfil. Un error de validación se propaga con el detalle de Pydantic."""
    return PerfilEmpresa.model_validate(json.loads(path.read_text(encoding="utf-8")))
