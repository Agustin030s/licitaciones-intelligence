"""Herramientas de búsqueda del investigador y del agente de requisitos.

- buscar_en_pliegos / buscar_en_normativa: búsqueda en el modo por defecto
  (RETRIEVAL_MODE; `vector` según la evaluación del ADR 0008).
- buscar_referencia_exacta: BM25 puro. El ADR 0008 decidió dejarlo como
  herramienta APARTE y no fusionarlo: es el mejor para referencias literales
  ("artículo 78", "1030/16", un número de proceso) y el peor para paráfrasis.
  Que lo elija el agente según la pregunta rinde más que mezclarlo siempre.
- leer_pagina: el texto completo de una página, para VERIFICAR una cita antes
  de afirmarla (los fragmentos son trozos de ~600 tokens).

Cada resultado lleva su etiqueta "[doc_id p.N]": es la cita que después exige
el validador.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Literal, Protocol

from langchain_core.tools import BaseTool, tool
from pydantic import BaseModel, Field

from backend.domain.company import normalizar
from backend.domain.licitacion import DOC_ID_PATTERN
from backend.rag.hybrid_retriever import SearchMode
from backend.rag.models import DocumentInfo, RetrievedChunk, SearchFilters
from backend.tools.base import ToolOutput, como_resultado, error_de_herramienta

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Dependencias (protocolos: en los tests se inyectan dobles en memoria)
# ---------------------------------------------------------------------------
class Buscador(Protocol):
    async def search(
        self,
        query: str,
        *,
        k: int | None = None,
        filters: SearchFilters | None = None,
        mode: SearchMode | None = None,
    ) -> list[RetrievedChunk]: ...


class Paginas(Protocol):
    async def get_page(self, doc_id: str, page: int) -> str: ...

    async def list_documents(self) -> list[DocumentInfo]: ...


# ---------------------------------------------------------------------------
# Salidas
# ---------------------------------------------------------------------------
class Fragmento(BaseModel):
    doc_id: str
    page: int
    etiqueta: str = Field(description="Cita lista para usar: [doc_id p.N].")
    doc_type: str | None = None
    seccion: str | None = None
    norma: str | None = None
    texto: str
    score: float


class ResultadoBusqueda(ToolOutput):
    consulta: str = ""
    modo: str = ""
    filtro: dict[str, str] = Field(default_factory=dict)
    nota: str | None = None
    fragmentos: list[Fragmento] = Field(default_factory=list)


class PaginaLeida(ToolOutput):
    doc_id: str = ""
    page: int = 0
    etiqueta: str = ""
    texto: str = ""
    truncada: bool = False


# ---------------------------------------------------------------------------
# Argumentos
# ---------------------------------------------------------------------------
class BuscarPliegosArgs(BaseModel):
    consulta: str = Field(min_length=3, max_length=300, description="Qué buscar, en lenguaje natural.")
    licitacion_id: str | None = Field(
        default=None,
        pattern=DOC_ID_PATTERN,
        description="doc_id del pliego (ej. 'pliego-anses-2026-...') para buscar SOLO en ese pliego.",
    )


class BuscarNormativaArgs(BaseModel):
    consulta: str = Field(min_length=3, max_length=300, description="Qué buscar, en lenguaje natural.")
    norma: str | None = Field(
        default=None,
        max_length=80,
        description="Opcional: limitar a una norma (ej. 'Decreto 1030/2016', 'PUByCG').",
    )


class BuscarExactaArgs(BaseModel):
    consulta: str = Field(
        min_length=2,
        max_length=200,
        description="Referencia LITERAL: 'artículo 78', '1030/16', un número de proceso o de expediente.",
    )
    doc_type: Literal["pliego", "normativa"] | None = None
    doc_id: str | None = Field(default=None, pattern=DOC_ID_PATTERN)


class LeerPaginaArgs(BaseModel):
    doc_id: str = Field(pattern=DOC_ID_PATTERN)
    page: int = Field(ge=1, le=5000)


# ---------------------------------------------------------------------------
# Toolkit
# ---------------------------------------------------------------------------
_ESPACIOS = re.compile(r"\s+")


def _fragmento(c: RetrievedChunk, max_chars: int) -> Fragmento:
    texto = _ESPACIOS.sub(" ", c.text).strip()
    return Fragmento(
        doc_id=c.doc_id,
        page=c.page,
        etiqueta=c.etiqueta,
        doc_type=c.metadata.get("doc_type"),
        seccion=c.metadata.get("section"),
        norma=c.metadata.get("norma"),
        texto=texto[:max_chars],
        score=round(c.score, 4),
    )


@dataclass
class SearchToolkit:
    """Crea las herramientas de búsqueda sobre un recuperador y un registro de páginas."""

    buscador: Buscador
    paginas: Paginas
    top_k: int = 5
    max_chars_fragmento: int = 1800
    max_chars_pagina: int = 9000
    _normas: list[str] | None = field(default=None, init=False, repr=False)

    async def normas_disponibles(self) -> list[str]:
        """Normas indexadas (de los rangos de secciones.csv), para resolver el filtro `norma`."""
        if self._normas is None:
            docs = await self.paginas.list_documents()
            self._normas = sorted({s.norma for d in docs for s in d.sections if s.incluir})
        return self._normas

    async def resolver_norma(self, pedida: str | None) -> tuple[str | None, str | None]:
        """El LLM escribe "1030/2016" o "decreto 1030"; el filtro exige el nombre exacto.

        Devuelve (norma exacta o None, nota). Si no hay una coincidencia ÚNICA se
        busca sin filtro y se avisa: un filtro mal resuelto devolvería cero resultados.
        """
        if not pedida:
            return None, None
        clave = normalizar(pedida)
        normas = await self.normas_disponibles()
        exactas = [n for n in normas if normalizar(n) == clave]
        parciales = exactas or [n for n in normas if clave in normalizar(n) or normalizar(n) in clave]
        if len(parciales) == 1:
            return parciales[0], None
        return (
            None,
            f"La norma '{pedida}' no coincide con una sola de las indexadas ({', '.join(normas)}): "
            "se buscó en toda la normativa.",
        )

    async def buscar(
        self, consulta: str, filtros: SearchFilters, *, modo: SearchMode | None = None, nota: str | None = None
    ) -> ResultadoBusqueda:
        resultados = await self.buscador.search(consulta, k=self.top_k, filters=filtros, mode=modo)
        return ResultadoBusqueda(
            consulta=consulta,
            modo=modo or "default",
            filtro=filtros.as_dict(),
            nota=nota if resultados else (nota or "Sin resultados: probá otra formulación o sin filtros."),
            fragmentos=[_fragmento(c, self.max_chars_fragmento) for c in resultados],
        )

    async def leer(self, doc_id: str, page: int) -> PaginaLeida:
        texto = _ESPACIOS.sub(" ", await self.paginas.get_page(doc_id, page)).strip()
        return PaginaLeida(
            doc_id=doc_id,
            page=page,
            etiqueta=f"[{doc_id} p.{page}]",
            texto=texto[: self.max_chars_pagina],
            truncada=len(texto) > self.max_chars_pagina,
        )

    # --- Herramientas LangChain ------------------------------------------------
    def tools(self, *, licitacion_fija: str | None = None) -> list[BaseTool]:
        """Herramientas del investigador. Con `licitacion_fija` (agente de requisitos),
        buscar_en_pliegos queda acotada a ese pliego aunque el LLM pida otro."""
        toolkit = self

        @tool("buscar_en_pliegos", args_schema=BuscarPliegosArgs, response_format="content_and_artifact")
        async def buscar_en_pliegos(consulta: str, licitacion_id: str | None = None) -> tuple[str, ResultadoBusqueda]:
            """Busca en los PLIEGOS de licitaciones (requisitos, garantías, plazos, experiencia, penalidades).
            Devuelve fragmentos con su cita [doc_id p.N]."""
            objetivo = licitacion_fija or licitacion_id
            try:
                salida = await toolkit.buscar(consulta, SearchFilters(doc_type="pliego", doc_id=objetivo))
            except Exception as exc:  # se informa al LLM en vez de cortar el bucle
                salida = error_de_herramienta(ResultadoBusqueda, "buscar_en_pliegos", exc, consulta=consulta)
            return como_resultado(salida)

        @tool("buscar_en_normativa", args_schema=BuscarNormativaArgs, response_format="content_and_artifact")
        async def buscar_en_normativa(consulta: str, norma: str | None = None) -> tuple[str, ResultadoBusqueda]:
            """Busca en la NORMATIVA de compras públicas (Decreto 1023/2001, Decreto 1030/2016,
            Pliego Único de Bases y Condiciones Generales, RG AFIP 4164/2017)."""
            try:
                exacta, nota = await toolkit.resolver_norma(norma)
                filtros = SearchFilters(doc_type="normativa", norma=exacta)
                salida = await toolkit.buscar(consulta, filtros, nota=nota)
            except Exception as exc:
                salida = error_de_herramienta(ResultadoBusqueda, "buscar_en_normativa", exc, consulta=consulta)
            return como_resultado(salida)

        @tool("buscar_referencia_exacta", args_schema=BuscarExactaArgs, response_format="content_and_artifact")
        async def buscar_referencia_exacta(
            consulta: str, doc_type: Literal["pliego", "normativa"] | None = None, doc_id: str | None = None
        ) -> tuple[str, ResultadoBusqueda]:
            """Búsqueda LITERAL por palabras (BM25). Usala para referencias exactas: 'artículo 78',
            '1030/16', un número de proceso o de expediente. Para preguntas en lenguaje natural
            usá buscar_en_pliegos o buscar_en_normativa."""
            objetivo = licitacion_fija if doc_type == "pliego" and licitacion_fija else doc_id
            try:
                salida = await toolkit.buscar(consulta, SearchFilters(doc_type=doc_type, doc_id=objetivo), modo="bm25")
            except Exception as exc:
                salida = error_de_herramienta(ResultadoBusqueda, "buscar_referencia_exacta", exc, consulta=consulta)
            return como_resultado(salida)

        @tool("leer_pagina", args_schema=LeerPaginaArgs, response_format="content_and_artifact")
        async def leer_pagina(doc_id: str, page: int) -> tuple[str, PaginaLeida]:
            """Lee el texto COMPLETO de una página para verificar una cita antes de afirmarla."""
            try:
                salida = await toolkit.leer(doc_id, page)
            except Exception as exc:  # p. ej. NotFoundError: página inexistente
                salida = error_de_herramienta(PaginaLeida, "leer_pagina", exc, doc_id=doc_id, page=page)
            return como_resultado(salida)

        return [buscar_en_pliegos, buscar_en_normativa, buscar_referencia_exacta, leer_pagina]

    def tools_de_requisitos(self, licitacion_id: str) -> list[BaseTool]:
        """Solo lo que necesita el agente de requisitos: el pliego fijo y la lectura de páginas."""
        return [t for t in self.tools(licitacion_fija=licitacion_id) if t.name in {"buscar_en_pliegos", "leer_pagina"}]
