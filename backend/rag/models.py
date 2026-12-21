"""Modelos del pipeline RAG: páginas cargadas, chunks con metadatos y resultados de búsqueda."""

from __future__ import annotations

import hashlib
from datetime import UTC, date, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from backend.domain.licitacion import DOC_ID_PATTERN

DocType = Literal["pliego", "normativa"]


def chunk_id(doc_id: str, page: int, chunk_index: int) -> str:
    """ID estable: sha256(doc_id + page + chunk_index). Reindexar el mismo documento
    produce los mismos IDs, por eso el upsert es idempotente (pisa, no duplica)."""
    return hashlib.sha256(f"{doc_id}|{page}|{chunk_index}".encode()).hexdigest()


def content_hash(texto: str) -> str:
    """Huella del texto: si no cambió, no se vuelve a pagar el embedding."""
    return hashlib.sha256(texto.encode()).hexdigest()[:16]


class PliegoMetadata(BaseModel):
    """Una fila de data/raw/pliegos/metadata.csv (la completa el usuario a mano)."""

    model_config = ConfigDict(str_strip_whitespace=True)

    id: str = Field(pattern=DOC_ID_PATTERN)
    organismo: str | None = None
    numero_proceso: str | None = None
    objeto: str | None = None
    monto_estimado: float | None = None
    fecha_apertura: date | None = None
    url_origen: str | None = None
    archivo: str | None = Field(default=None, description="Nombre del PDF si no es <id>.pdf.")
    # Columnas agregadas por el usuario al final del CSV. Se leen POR NOMBRE (DictReader),
    # así que el orden de las columnas no importa y una columna desconocida se ignora.
    expediente: str | None = None
    estado: str | None = None
    moneda: str | None = None
    # Texto y no número: COMPR.AR puede adjudicar en dos monedas ("13361.67 USD + 206315000.00 ARS").
    monto_adjudicado: str | None = None
    duracion_contrato: str | None = None
    garantia_oferta_pct: float | None = None
    garantia_cumplimiento_pct: float | None = None
    documento_gde: str | None = None
    fecha_descarga: date | None = None


class NormativaSection(BaseModel):
    """Una fila de data/raw/normativa/secciones.csv: un rango de páginas de un PDF normativo.

    El compendio de la ONC tiene 988 páginas y ~40 normas; indexarlo entero llenaría el
    RAG de comunicaciones operativas (pasajes aéreos, combustible, agua potable) que
    compiten con los artículos que importan. Los rangos se toman del índice impreso del
    compendio y conservan la numeración ORIGINAL del PDF: la cita [doc_id p.N] sigue
    abriendo la página correcta.
    """

    model_config = ConfigDict(str_strip_whitespace=True)

    doc_id: str = Field(pattern=DOC_ID_PATTERN)
    norma: str = Field(min_length=3, max_length=80)
    desde: int = Field(ge=1)
    hasta: int = Field(ge=1)
    incluir: bool = True
    nota: str | None = None

    @model_validator(mode="after")
    def _rango_valido(self) -> NormativaSection:
        if self.hasta < self.desde:
            raise ValueError(f"rango invertido: {self.desde}-{self.hasta}")
        return self

    @property
    def paginas(self) -> range:
        return range(self.desde, self.hasta + 1)


class PageText(BaseModel):
    """El texto de UNA página de un documento (la unidad de cita)."""

    doc_id: str = Field(pattern=DOC_ID_PATTERN)
    doc_type: DocType
    source_file: str
    page: int = Field(ge=1)
    text: str
    norma: str | None = Field(default=None, description="Norma a la que pertenece la página (solo normativa).")


class ChunkMetadata(BaseModel):
    doc_id: str
    doc_type: DocType
    source_file: str
    page: int
    section: str | None = None
    norma: str | None = None
    organismo: str | None = None
    numero_proceso: str | None = None
    chunk_index: int
    token_count: int
    content_hash: str
    ingested_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat(timespec="seconds"))
    ingested_ts: int = Field(default_factory=lambda: int(datetime.now(UTC).timestamp()))

    def to_store(self) -> dict[str, str | int | float | bool]:
        """Metadatos planos para el vector store (Chroma y Pinecone no aceptan None)."""
        return {k: v for k, v in self.model_dump().items() if v is not None}


class Chunk(BaseModel):
    id: str
    text: str
    metadata: ChunkMetadata


class RetrievedChunk(BaseModel):
    """Un resultado de búsqueda, con su procedencia (qué recuperador lo trajo) y su puntaje."""

    chunk_id: str
    text: str
    metadata: dict[str, Any]
    score: float = Field(description="RRF ponderado, o relevance_score si se rerankeó.")
    retrievers: list[Literal["bm25", "vector"]] = Field(default_factory=list)
    reranked: bool = False

    @property
    def doc_id(self) -> str:
        return str(self.metadata.get("doc_id", ""))

    @property
    def page(self) -> int:
        return int(self.metadata.get("page", 0))

    @property
    def etiqueta(self) -> str:
        return f"[{self.doc_id} p.{self.page}]"


class SearchFilters(BaseModel):
    """Filtros de metadatos soportados por TODOS los recuperadores (BM25 y vectorial)."""

    doc_type: DocType | None = None
    doc_id: str | None = Field(default=None, pattern=DOC_ID_PATTERN)
    # "Decreto 1030/2016" o "PUByCG": en el compendio hay dos "ARTÍCULO 78" de normas
    # distintas; el filtro permite que el agente busque en una sola.
    norma: str | None = None

    def matches(self, metadata: dict[str, Any]) -> bool:
        return all(metadata.get(k) == v for k, v in self.as_dict().items())

    def as_dict(self) -> dict[str, str]:
        return {k: v for k, v in self.model_dump().items() if v is not None}

    @property
    def cache_key(self) -> tuple[str | None, str | None, str | None]:
        return (self.doc_type, self.doc_id, self.norma)


class DocumentInfo(BaseModel):
    """Entrada del registro de documentos indexados (lo sirve GET /documents)."""

    doc_id: str
    doc_type: DocType
    source_file: str
    pages: int
    chunks: int
    title: str | None = None
    organismo: str | None = None
    numero_proceso: str | None = None
    skipped_pages: list[int] = Field(default_factory=list, description="Páginas sin texto extraíble.")
    sections: list[NormativaSection] = Field(
        default_factory=list, description="Rangos indexados (vacío = documento completo)."
    )
    ingested_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat(timespec="seconds"))
