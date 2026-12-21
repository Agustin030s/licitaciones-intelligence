"""Carga de documentos POR PÁGINA (pliegos y normativa) y de metadata.csv.

- PDF con pypdf (BSD, ver ADR 0005). La extracción es síncrona y CPU-bound:
  corre en `asyncio.to_thread` para no bloquear el event loop.
- Un PDF escaneado (casi sin texto extraíble) se SALTEA con un warning claro:
  esta versión no hace OCR. Indexarlo daría chunks vacíos que contaminarían BM25.
- `.txt` con páginas separadas por form feed (\\f) también se acepta: lo usan los
  tests (fixtures sin PDFs reales) y sirve para normas copiadas de InfoLEG en texto.
- Un documento normativo puede indexarse por RANGOS de páginas (secciones.csv): solo
  se extraen esas páginas (el compendio de la ONC tiene 988) y cada una queda marcada
  con su norma. La numeración original se conserva para que las citas sigan valiendo.
"""

from __future__ import annotations

import asyncio
import csv
import itertools
import logging
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import ValidationError

from backend.rag.models import DocType, NormativaSection, PageText, PliegoMetadata

logger = logging.getLogger(__name__)

SUPPORTED_SUFFIXES = (".pdf", ".txt")
PAGE_SEPARATOR = "\f"


@dataclass
class LoadedDocument:
    doc_id: str
    doc_type: DocType
    path: Path
    pages: list[PageText] = field(default_factory=list)
    total_pages: int = 0
    empty_pages: list[int] = field(default_factory=list)
    skipped_reason: str | None = None
    metadata: PliegoMetadata | None = None
    # Rangos incluidos (vacío = documento completo) y los excluidos, para el reporte del dry-run.
    sections: list[NormativaSection] = field(default_factory=list)
    excluded_sections: list[NormativaSection] = field(default_factory=list)

    @property
    def skipped(self) -> bool:
        return self.skipped_reason is not None


def slugify_doc_id(nombre: str) -> str:
    """'Pliego ANSES Nº 12-2026' -> 'pliego-anses-n-12-2026' (formato válido de doc_id)."""
    ascii_ = unicodedata.normalize("NFKD", nombre).encode("ascii", "ignore").decode().lower()
    slug = re.sub(r"[^a-z0-9_\-]+", "-", ascii_).strip("-_")
    return re.sub(r"-{2,}", "-", slug)[:80]


# ---------------------------------------------------------------------------
# metadata.csv
# ---------------------------------------------------------------------------
def _leer_csv(path: Path) -> list[dict[str, str]] | None:
    if not path.exists():
        return None
    with path.open(encoding="utf-8-sig", newline="") as f:  # utf-8-sig: tolera el BOM de Excel
        return [fila for fila in csv.DictReader(f) if any((v or "").strip() for v in fila.values())]


async def load_pliegos_metadata(path: Path) -> dict[str, PliegoMetadata]:
    """Lee metadata.csv y devuelve {doc_id: metadata}. Las filas inválidas se informan y se ignoran."""
    filas = await asyncio.to_thread(_leer_csv, path)
    if filas is None:
        logger.warning("No existe %s: los pliegos se indexan sin organismo ni número de proceso.", path)
        return {}
    resultado: dict[str, PliegoMetadata] = {}
    for numero, fila in enumerate(filas, start=2):  # la fila 1 es el encabezado
        limpia = {k.strip(): (v.strip() or None) for k, v in fila.items() if k}
        try:
            meta = PliegoMetadata.model_validate(limpia)
        except ValidationError as exc:
            campos = ", ".join(str(e["loc"][0]) for e in exc.errors())
            logger.warning("metadata.csv fila %d ignorada (campos inválidos: %s)", numero, campos)
            continue
        resultado[meta.id] = meta
    return resultado


async def load_normativa_sections(path: Path | None) -> dict[str, list[NormativaSection]]:
    """Lee secciones.csv -> {doc_id: [secciones en orden de página]} (incluidas y excluidas).

    Un documento SIN filas se indexa completo. Las filas inválidas se informan y se
    ignoran; dos rangos INCLUIDOS que se pisan son un error (la misma página quedaría
    asignada a dos normas).
    """
    if path is None:
        return {}
    filas = await asyncio.to_thread(_leer_csv, path)
    if filas is None:
        return {}
    resultado: dict[str, list[NormativaSection]] = {}
    for numero, fila in enumerate(filas, start=2):
        limpia: dict[str, str | bool | None] = {k.strip(): (v.strip() or None) for k, v in fila.items() if k}
        incluir = limpia.get("incluir")
        if isinstance(incluir, str):
            # Planilla editada a mano: acepta "si", "sí", "x"... todo lo demás es "no".
            limpia["incluir"] = incluir.lower() in {"si", "sí", "s", "true", "1", "x"}
        try:
            seccion = NormativaSection.model_validate(limpia)
        except ValidationError as exc:
            campos = ", ".join(str(e["loc"][0]) if e["loc"] else e["msg"] for e in exc.errors())
            logger.warning("%s fila %d ignorada (%s)", path.name, numero, campos)
            continue
        resultado.setdefault(seccion.doc_id, []).append(seccion)
    for doc_id, secciones in resultado.items():
        secciones.sort(key=lambda s: s.desde)
        incluidas = [s for s in secciones if s.incluir]
        for anterior, siguiente in itertools.pairwise(incluidas):
            if siguiente.desde <= anterior.hasta:
                raise ValueError(
                    f"{path.name}: '{anterior.norma}' ({anterior.desde}-{anterior.hasta}) y "
                    f"'{siguiente.norma}' ({siguiente.desde}-{siguiente.hasta}) se pisan en {doc_id}."
                )
    return resultado


# ---------------------------------------------------------------------------
# Extracción por página
# ---------------------------------------------------------------------------
def _pdf_pages(path: Path, paginas: set[int] | None) -> tuple[int, dict[int, str]]:
    from pypdf import PdfReader

    reader = PdfReader(path)
    if reader.is_encrypted:
        # Muchos PDFs oficiales vienen "cifrados" sin contraseña (solo restricciones de copia).
        reader.decrypt("")
    total = len(reader.pages)
    # pypdf parsea cada página recién al pedirla: con rangos, el compendio de 988
    # páginas se lee en una fracción del tiempo.
    numeros = sorted(p for p in paginas if p <= total) if paginas is not None else range(1, total + 1)
    return total, {n: (reader.pages[n - 1].extract_text() or "") for n in numeros}


def _txt_pages(path: Path, paginas: set[int] | None) -> tuple[int, dict[int, str]]:
    todas = path.read_text(encoding="utf-8").split(PAGE_SEPARATOR)
    return len(todas), {n: t for n, t in enumerate(todas, start=1) if paginas is None or n in paginas}


def extract_pages(path: Path, paginas: set[int] | None = None) -> tuple[int, dict[int, str]]:
    """(total de páginas, {número: texto crudo}) de las páginas pedidas, o de todas.

    Síncrono: desde código async usar `load_document`.
    """
    if path.suffix.lower() == ".pdf":
        return _pdf_pages(path, paginas)
    if path.suffix.lower() == ".txt":
        return _txt_pages(path, paginas)
    raise ValueError(f"Formato no soportado: {path.suffix}")


async def load_document(
    path: Path,
    doc_type: DocType,
    *,
    min_chars_per_page: int,
    metadata: PliegoMetadata | None = None,
    doc_id: str | None = None,
    sections: list[NormativaSection] | None = None,
) -> LoadedDocument:
    """Carga un documento por página. Nunca lanza por un PDF ilegible: lo marca como salteado.

    `sections`: todas las filas de secciones.csv de este documento. Si hay, se indexan
    solo las páginas de las secciones incluidas; si no hay, el documento completo.
    """
    doc = LoadedDocument(doc_id=doc_id or slugify_doc_id(path.stem), doc_type=doc_type, path=path, metadata=metadata)
    norma_de: dict[int, str] = {}
    if sections:
        doc.sections = [s for s in sections if s.incluir]
        doc.excluded_sections = [s for s in sections if not s.incluir]
        if not doc.sections:
            doc.skipped_reason = "todas sus secciones están marcadas incluir=no en secciones.csv"
            logger.warning("Documento salteado %s: %s", path.name, doc.skipped_reason)
            return doc
        norma_de = {n: s.norma for s in doc.sections for n in s.paginas}
    try:
        total, crudas = await asyncio.to_thread(extract_pages, path, set(norma_de) if norma_de else None)
    except Exception as exc:
        doc.skipped_reason = f"no se pudo leer ({type(exc).__name__}: {exc})"
        logger.warning("Documento salteado %s: %s", path.name, doc.skipped_reason)
        return doc

    doc.total_pages = total
    fuera = [s.norma for s in doc.sections if s.hasta > total]
    if fuera:
        logger.warning("%s tiene %d páginas: se recortan los rangos de %s", path.name, total, fuera)
    caracteres = [len(t.strip()) for t in crudas.values()]
    promedio = sum(caracteres) / len(caracteres) if caracteres else 0
    if promedio < min_chars_per_page:
        doc.skipped_reason = (
            f"parece escaneado: {promedio:.0f} caracteres por página en promedio (mínimo {min_chars_per_page}). "
            "Esta versión no hace OCR; conseguí una versión con texto o pasalo por un OCR antes de indexarlo."
        )
        logger.warning("Documento salteado %s: %s", path.name, doc.skipped_reason)
        return doc

    for numero, texto in crudas.items():
        if len(texto.strip()) < min_chars_per_page:
            doc.empty_pages.append(numero)  # carátulas, páginas en blanco o imágenes sueltas
            continue
        doc.pages.append(
            PageText(
                doc_id=doc.doc_id,
                doc_type=doc_type,
                source_file=path.name,
                page=numero,
                text=texto,
                norma=norma_de.get(numero),
            )
        )
    if doc.empty_pages:
        logger.info("%s: %d páginas sin texto extraíble %s", path.name, len(doc.empty_pages), doc.empty_pages)
    return doc


def discover_documents(directorio: Path) -> list[Path]:
    """Archivos soportados de un directorio, en orden estable."""
    if not directorio.exists():
        return []
    return sorted(p for p in directorio.iterdir() if p.is_file() and p.suffix.lower() in SUPPORTED_SUFFIXES)


async def load_corpus(
    pliegos_dir: Path,
    normativa_dir: Path,
    metadata_path: Path,
    *,
    min_chars_per_page: int,
    sections_path: Path | None = None,
) -> list[LoadedDocument]:
    """Carga pliegos y normativa.

    Los pliegos se cruzan con metadata.csv por doc_id (o por la columna `archivo`); la
    normativa, con secciones.csv por doc_id (sin filas = documento completo).
    """
    metadata = await load_pliegos_metadata(metadata_path)
    secciones = await load_normativa_sections(sections_path)
    por_archivo = {m.archivo: m for m in metadata.values() if m.archivo}

    tareas = []
    for path in discover_documents(pliegos_dir):
        meta = por_archivo.get(path.name) or metadata.get(slugify_doc_id(path.stem))
        if meta is None:
            logger.warning("%s no tiene fila en metadata.csv: se indexa sin organismo ni número de proceso.", path.name)
        tareas.append(
            load_document(
                path,
                "pliego",
                min_chars_per_page=min_chars_per_page,
                metadata=meta,
                doc_id=meta.id if meta else None,
            )
        )
    for path in discover_documents(normativa_dir):
        doc_id = slugify_doc_id(path.stem)
        tareas.append(
            load_document(path, "normativa", min_chars_per_page=min_chars_per_page, sections=secciones.get(doc_id))
        )
    sin_documento = set(secciones) - {slugify_doc_id(p.stem) for p in discover_documents(normativa_dir)}
    if sin_documento:
        logger.warning("secciones.csv menciona documentos que no están en %s: %s", normativa_dir, sorted(sin_documento))

    documentos = list(await asyncio.gather(*tareas))
    ids = [d.doc_id for d in documentos]
    duplicados = {i for i in ids if ids.count(i) > 1}
    if duplicados:
        raise ValueError(f"doc_id duplicados entre archivos: {sorted(duplicados)}. Renombrá los archivos.")
    return documentos
