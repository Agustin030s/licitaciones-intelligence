"""Esquemas de documentos indexados y del visor de páginas."""

from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import BaseModel, Field

DocType = Literal["pliego", "normativa"]


class DocumentOut(BaseModel):
    doc_id: str = Field(examples=["pliego-anses-2026-001"])
    doc_type: DocType
    title: str | None = None
    source_file: str
    pages: int
    chunks: int
    organismo: str | None = None
    numero_proceso: str | None = None
    objeto: str | None = Field(default=None, description="Objeto de la contratación (metadata.csv).")
    titulo_corto: str | None = Field(
        default=None,
        description="Objeto abreviado + organismo, para listas y encabezados.",
        examples=["Desarrollo de software, Ministerio del Interior"],
    )
    fecha_apertura: date | None = Field(default=None, description="Fecha y hora acto de apertura (portal COMPR.AR).")
    documento_gde: str | None = Field(default=None, examples=["PLIEG-2025-75375487-APN-DCYS#MI"])
    has_pdf: bool = Field(description="True si el PDF original está disponible para el visor.")


class DocumentList(BaseModel):
    items: list[DocumentOut]
    total: int


class PageOut(BaseModel):
    doc_id: str
    page: int
    text: str
    highlight: str | None = Field(default=None, description="Fragmento a resaltar (el texto citado), si se pidió.")
    documento_gde: str | None = Field(default=None, description="Número GDE del documento (encabezado de la hoja).")
    total_pages: int | None = None
    pdf_url: str | None = None
