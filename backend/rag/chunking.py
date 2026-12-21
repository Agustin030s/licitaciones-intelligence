"""Chunking por tokens (600/80 por defecto) que respeta artículos y cláusulas.

Decisiones:
- **Un chunk nunca cruza páginas.** La página es la unidad de cita: `[doc_id p.N]`
  tiene que apuntar a UNA página que el visor pueda abrir y resaltar.
- **Las secciones (ARTÍCULO, CLÁUSULA, títulos en mayúsculas) son la unidad natural.**
  Una sección que entra en el límite queda en un solo chunk. Las secciones cortas y
  consecutivas de la misma página se agrupan, para no generar chunks de 20 tokens que
  no dicen nada. Una sección larga se parte por tokens con solapamiento, cortando
  primero en párrafos, después en oraciones.
- **El solapamiento solo se aplica dentro de una misma sección.** Solapar entre
  artículos distintos mezclaría normas en un mismo chunk.
- **La sección continúa entre páginas.** Si el artículo 78 empieza en la p. 30 y sigue
  en la p. 31, los chunks de la p. 31 también llevan section="ARTÍCULO 78".
- **Los chunks que continúan una sección empiezan con su encabezado,** para que BM25 y
  los embeddings sepan de qué artículo hablan.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

import tiktoken
from langchain_text_splitters import RecursiveCharacterTextSplitter

from backend.rag.models import Chunk, ChunkMetadata, PageText, chunk_id, content_hash

# ARTÍCULO 78.- / ART. 78 / Artículo 5° / CLÁUSULA 12 / CAPÍTULO III / TÍTULO II / ANEXO I
_HEADER_KEYWORD = re.compile(
    r"^\s*(?:ART[ÍI]CULO|ART\.|CL[ÁA]USULA|CAP[ÍI]TULO|T[ÍI]TULO|ANEXO|SECCI[ÓO]N|INCISO)\s*"
    r"(?:N[°º.]?\s*)?[0-9IVXLC]+[A-Za-z]?\b",
    re.IGNORECASE,
)
# Título en mayúsculas: 2 a 12 palabras, sin punto final, con al menos 6 letras.
_HEADER_CAPS = re.compile(r"^[A-ZÁÉÍÓÚÑÜ0-9][A-ZÁÉÍÓÚÑÜ0-9 ,;:()/\-–.°º]{4,100}$")
MAX_SECTION_LABEL = 80
MAX_GROUP_LABEL = 160  # etiqueta de varias secciones cortas agrupadas
SECTION_SEPARATORS = ["\n\n", "\n", ". ", "; ", ", ", " ", ""]


@lru_cache(maxsize=4)
def _encoding(nombre: str) -> tiktoken.Encoding:
    return tiktoken.get_encoding(nombre)


def count_tokens(texto: str, encoding: str = "cl100k_base") -> int:
    return len(_encoding(encoding).encode(texto, disallowed_special=()))


def detect_section(linea: str) -> str | None:
    """Devuelve la etiqueta de sección si la línea es un encabezado; None si no lo es.

    En los PDFs oficiales es común que el encabezado y el cuerpo vengan en la MISMA
    línea ("ARTÍCULO 73.- IMPUGNACIÓN DEL DICTAMEN. Los interesados podrán..."). Por
    eso, con palabra clave, la línea puede ser larga: la etiqueta es la palabra clave
    con su número más el título, hasta el primer punto.
    """
    limpia = linea.strip()
    if not limpia:
        return None
    clave = _HEADER_KEYWORD.match(limpia)
    if clave:
        resto = limpia[clave.end() :].lstrip(" .-–—:°º")
        titulo = re.split(r"(?<=[^\d])\.(?:\s|$)", resto, maxsplit=1)[0].strip()
        etiqueta = clave.group(0).strip()
        if titulo and len(titulo) <= MAX_SECTION_LABEL:
            etiqueta = f"{etiqueta}.- {titulo}"
        return etiqueta[:MAX_SECTION_LABEL].rstrip(" .-–:")
    if len(limpia) > 120:
        return None
    letras = [c for c in limpia if c.isalpha()]
    palabras = limpia.split()
    if (
        _HEADER_CAPS.match(limpia)
        and len(letras) >= 6
        and 2 <= len(palabras) <= 12
        and all(c.isupper() for c in letras)
        and not limpia.endswith(".")
    ):
        return limpia[:MAX_SECTION_LABEL]
    return None


@dataclass
class _Bloque:
    section: str | None
    texto: str
    continua: bool  # True si es la continuación de una sección que empezó en una página anterior

    @property
    def solo_titulo(self) -> bool:
        """Un bloque que es solo un encabezado ("TÍTULO III") no tiene contenido propio."""
        lineas = [linea.strip() for linea in self.texto.splitlines() if linea.strip()]
        # Una sola línea que no agrega nada a la etiqueta. "ARTÍCULO 73.- ... Los interesados
        # podrán..." también es UNA línea, pero tiene cuerpo: no es solo título.
        return (
            not self.continua and len(lineas) <= 1 and len(lineas[0] if lineas else "") <= len(self.section or "") + 5
        )


def split_into_sections(texto: str, seccion_previa: str | None) -> list[_Bloque]:
    """Corta una página en bloques: uno por encabezado detectado."""
    bloques: list[_Bloque] = []
    actual = _Bloque(section=seccion_previa, texto="", continua=seccion_previa is not None)
    for linea in texto.split("\n"):
        etiqueta = detect_section(linea)
        if etiqueta is not None:
            if actual.texto.strip():
                bloques.append(actual)
            actual = _Bloque(section=etiqueta, texto="", continua=False)
        actual.texto += linea + "\n"
    if actual.texto.strip():
        bloques.append(actual)
    return bloques


class Chunker:
    """Convierte las páginas LIMPIAS de un documento en chunks con metadatos completos."""

    def __init__(
        self,
        *,
        chunk_size: int = 600,
        chunk_overlap: int = 80,
        encoding: str = "cl100k_base",
        min_chunk_tokens: int = 120,
    ) -> None:
        if chunk_overlap >= chunk_size:
            raise ValueError("chunk_overlap debe ser menor que chunk_size")
        self.chunk_size = chunk_size
        self.chunk_overlap = chunk_overlap
        self.encoding = encoding
        self.min_chunk_tokens = min_chunk_tokens
        self._splitters: dict[int, RecursiveCharacterTextSplitter] = {}

    def _tokens(self, texto: str) -> int:
        return count_tokens(texto, self.encoding)

    def _splitter(self, tamano: int) -> RecursiveCharacterTextSplitter:
        """Splitter para un tamaño útil dado (chunk_size menos lo reservado para encabezados)."""
        if tamano not in self._splitters:
            self._splitters[tamano] = RecursiveCharacterTextSplitter.from_tiktoken_encoder(
                encoding_name=self.encoding,
                chunk_size=tamano,
                chunk_overlap=min(self.chunk_overlap, tamano - 1),
                separators=SECTION_SEPARATORS,
                keep_separator="end",
            )
        return self._splitters[tamano]

    def _unidades(self, bloques: list[_Bloque], reserva: int = 0) -> list[tuple[str | None, str]]:
        """Agrupa bloques cortos consecutivos y parte los largos. Devuelve (sección, texto).

        `reserva`: tokens que ocupará un prefijo común a todos los chunks (la norma).
        """
        limite = self.chunk_size - reserva
        unidades: list[tuple[str | None, str]] = []
        pendiente: list[_Bloque] = []

        def volcar() -> None:
            if not pendiente:
                return
            # La etiqueta la dan los bloques con contenido: un título suelto ("TÍTULO III") que
            # precede a un artículo no debe tapar al artículo en los metadatos.
            con_cuerpo = [b.section for b in pendiente if b.section and not b.solo_titulo]
            secciones = con_cuerpo or [b.section for b in pendiente if b.section]
            etiqueta = " | ".join(dict.fromkeys(secciones))[:MAX_GROUP_LABEL] or None
            unidades.append((etiqueta, "\n".join(b.texto.strip() for b in pendiente)))
            pendiente.clear()

        for bloque in bloques:
            texto = bloque.texto.strip()
            # La continuación de una sección de otra página lleva su encabezado; se cuenta
            # ANTES de decidir si entra, para que ningún chunk supere chunk_size.
            con_encabezado = (
                f"{bloque.section} (cont.)\n{texto}"
                if bloque.continua and bloque.section and not texto.startswith(bloque.section)
                else texto
            )
            tokens = self._tokens(con_encabezado)
            if tokens > limite:
                volcar()
                # Se reserva lugar para el encabezado "(cont.)" en cada parte.
                encabezado = self._tokens(f"{bloque.section} (cont.)\n") if bloque.section else 0
                for i, parte in enumerate(self._splitter(limite - encabezado).split_text(texto)):
                    # Las partes 2..N (y una continuación de otra página) llevan el encabezado de su sección.
                    if bloque.section and (i > 0 or bloque.continua) and not parte.startswith(bloque.section):
                        parte = f"{bloque.section} (cont.)\n{parte}"
                    unidades.append((bloque.section, parte))
                continue
            if con_encabezado is not texto:
                bloque = _Bloque(bloque.section, con_encabezado, True)
            # ¿Entra junto a lo pendiente? Solo se agrupan bloques cortos.
            acumulado = sum(self._tokens(b.texto) for b in pendiente)
            # +len(pendiente): cada "\n" de unión puede costar un token.
            if pendiente and (acumulado + tokens + len(pendiente) > limite or acumulado >= self.min_chunk_tokens):
                volcar()
            pendiente.append(bloque)
        volcar()
        return unidades

    def chunk_document(
        self,
        paginas: list[PageText],
        *,
        organismo: str | None = None,
        numero_proceso: str | None = None,
    ) -> list[Chunk]:
        """Chunks de un documento entero (las páginas ya deben estar limpias).

        Cada chunk empieza con una línea de contexto ("contextual chunk header"):
        - normativa: "[Decreto 1030/2016]". El compendio tiene un ARTÍCULO 78 en el
          Decreto 1030 y otro en el Pliego Único; sin el prefijo ni BM25 ni los
          embeddings podrían distinguirlos.
        - pliego: "[organismo · número de proceso]". El texto de un pliego casi nunca
          repite quién lo emite; sin el prefijo, "¿qué pide ANSES?" no encuentra nada.
        Cuesta ~15 tokens por chunk y se descuenta del límite de chunk_size.
        """
        contexto_doc = " · ".join(x for x in (organismo, numero_proceso) if x)
        chunks: list[Chunk] = []
        seccion: str | None = None
        anterior: PageText | None = None
        for pagina in sorted(paginas, key=lambda p: p.page):
            # Una sección no continúa a través de un salto de rango ni de un cambio de norma.
            if anterior is not None and (pagina.page != anterior.page + 1 or pagina.norma != anterior.norma):
                seccion = None
            anterior = pagina
            contexto = pagina.norma or contexto_doc
            prefijo = f"[{contexto}]\n" if contexto else ""
            bloques = split_into_sections(pagina.text, seccion)
            if bloques and bloques[-1].section:
                seccion = bloques[-1].section
            for indice, (etiqueta, cuerpo) in enumerate(self._unidades(bloques, self._tokens(prefijo))):
                texto = prefijo + cuerpo
                meta: dict[str, Any] = {
                    "doc_id": pagina.doc_id,
                    "doc_type": pagina.doc_type,
                    "source_file": pagina.source_file,
                    "page": pagina.page,
                    "section": etiqueta,
                    "norma": pagina.norma,
                    "organismo": organismo,
                    "numero_proceso": numero_proceso,
                    "chunk_index": indice,
                    "token_count": self._tokens(texto),
                    "content_hash": content_hash(texto),
                }
                chunks.append(
                    Chunk(
                        id=chunk_id(pagina.doc_id, pagina.page, indice),
                        text=texto,
                        metadata=ChunkMetadata(**meta),
                    )
                )
        return chunks
