"""Ingesta: cargar → limpiar → chunkear → embeber → upsert. Idempotente e incremental.

- `dry_run=True`: hace todo menos embeber y escribir. No necesita keys ni vector store.
  Sirve para revisar con mis PDFs cuántas páginas, chunks y secciones salen, y cuáles
  documentos se saltean, antes de gastar en embeddings.
- **Idempotente:** los IDs son estables (sha256(doc_id|page|chunk_index)). Si un chunk ya
  existe con el mismo `content_hash`, NO se vuelve a embeber: la segunda corrida sin
  cambios hace 0 llamadas a Voyage.
- **Incremental:** si un documento cambió, se re-embeben solo sus chunks nuevos o
  modificados, y se borran los que ya no existen. Si un documento se borró del disco,
  se elimina del índice y del registro.
- `reindex=True`: borra la colección y el registro y reconstruye todo. Es obligatorio
  al cambiar el modelo de embeddings (el store lo exige).
"""

from __future__ import annotations

import logging
from collections import Counter

from pydantic import BaseModel, Field

from backend.core.config import Settings
from backend.rag.chunking import Chunker
from backend.rag.cleaning import clean_document
from backend.rag.embeddings import Embedder
from backend.rag.loaders import LoadedDocument, load_corpus
from backend.rag.models import Chunk, DocumentInfo, PageText
from backend.rag.registry import DocumentRegistry
from backend.rag.vector_store import VectorStore

logger = logging.getLogger(__name__)


class SectionReport(BaseModel):
    """Lo que aporta cada rango de secciones.csv (para decidir qué normas indexar)."""

    norma: str
    desde: int
    hasta: int
    incluida: bool
    paginas: int = 0
    chunks: int = 0
    tokens: int = 0
    nota: str | None = None


class DocumentReport(BaseModel):
    doc_id: str
    doc_type: str
    source_file: str
    total_pages: int
    indexed_pages: int
    empty_pages: list[int] = Field(default_factory=list)
    chunks: int = 0
    tokens: int = 0
    max_chunk_tokens: int = 0
    sections_detected: int = 0
    sample_sections: list[str] = Field(default_factory=list)
    organismo: str | None = None
    numero_proceso: str | None = None
    skipped_reason: str | None = None
    sections: list[SectionReport] = Field(default_factory=list)
    embedded: int = 0
    unchanged: int = 0
    deleted: int = 0


class IngestReport(BaseModel):
    dry_run: bool
    reindex: bool
    embedding_model: str
    documents: list[DocumentReport] = Field(default_factory=list)
    removed_documents: list[str] = Field(default_factory=list)

    @property
    def indexed(self) -> list[DocumentReport]:
        return [d for d in self.documents if d.skipped_reason is None]

    @property
    def skipped(self) -> list[DocumentReport]:
        return [d for d in self.documents if d.skipped_reason is not None]

    def totals(self) -> dict[str, int]:
        return {
            "documentos": len(self.indexed),
            "salteados": len(self.skipped),
            "paginas": sum(d.indexed_pages for d in self.indexed),
            "chunks": sum(d.chunks for d in self.indexed),
            "tokens": sum(d.tokens for d in self.indexed),
            "embebidos": sum(d.embedded for d in self.indexed),
            "sin_cambios": sum(d.unchanged for d in self.indexed),
            "borrados": sum(d.deleted for d in self.indexed),
        }


def prepare_document(doc: LoadedDocument, chunker: Chunker) -> tuple[list[PageText], list[Chunk]]:
    """Limpia las páginas de un documento y lo chunkea (sin E/S)."""
    limpias = clean_document([p.text for p in doc.pages])
    paginas = [p.model_copy(update={"text": t}) for p, t in zip(doc.pages, limpias, strict=True) if t.strip()]
    meta = doc.metadata
    chunks = chunker.chunk_document(
        paginas,
        organismo=meta.organismo if meta else None,
        numero_proceso=meta.numero_proceso if meta else None,
    )
    return paginas, chunks


class Indexer:
    def __init__(
        self,
        settings: Settings,
        *,
        store: VectorStore | None = None,
        embedder: Embedder | None = None,
        registry: DocumentRegistry | None = None,
        use_sections: bool = True,
    ) -> None:
        self.settings = settings
        # False = ignorar secciones.csv e indexar la normativa completa (para comparar en el dry-run).
        self.use_sections = use_sections
        self.store = store
        self.embedder = embedder
        self.registry = registry or DocumentRegistry(settings.registry_dir)
        self.chunker = Chunker(
            chunk_size=settings.chunk_size_tokens,
            chunk_overlap=settings.chunk_overlap_tokens,
            encoding=settings.tiktoken_encoding,
        )

    async def run(self, *, dry_run: bool = False, reindex: bool = False) -> IngestReport:
        s = self.settings
        reporte = IngestReport(dry_run=dry_run, reindex=reindex, embedding_model=s.embedding_model)
        documentos = await load_corpus(
            s.pliegos_dir,
            s.normativa_dir,
            s.pliegos_metadata_path,
            min_chars_per_page=s.min_chars_per_page,
            sections_path=s.sections_path if self.use_sections else None,
        )

        if not dry_run:
            if self.store is None or self.embedder is None:
                raise ValueError("La ingesta real necesita un vector store y un embedder (o usar dry_run=True).")
            if reindex:
                logger.warning("--reindex: se borra la colección y el registro.")
                await self.store.reset()
                await self.registry.clear()
            await self.store.ensure(embedding_model=s.embedding_model, dimension=s.embedding_dimension, create=True)

        for doc in documentos:
            info = DocumentReport(
                doc_id=doc.doc_id,
                doc_type=doc.doc_type,
                source_file=doc.path.name,
                total_pages=doc.total_pages,
                indexed_pages=len(doc.pages),
                empty_pages=doc.empty_pages,
                skipped_reason=doc.skipped_reason,
                organismo=doc.metadata.organismo if doc.metadata else None,
                numero_proceso=doc.metadata.numero_proceso if doc.metadata else None,
            )
            reporte.documents.append(info)
            if doc.skipped:
                continue
            paginas, chunks = prepare_document(doc, self.chunker)
            secciones = Counter(c.metadata.section for c in chunks if c.metadata.section)
            info.indexed_pages = len(paginas)
            info.chunks = len(chunks)
            info.tokens = sum(c.metadata.token_count for c in chunks)
            info.max_chunk_tokens = max((c.metadata.token_count for c in chunks), default=0)
            info.sections_detected = len(secciones)
            info.sample_sections = [sec for sec, _ in secciones.most_common(5)]
            info.sections = self._reporte_secciones(doc, paginas, chunks)
            if not dry_run:
                await self._sync_document(doc, paginas, chunks, info)

        if not dry_run:
            reporte.removed_documents = await self._remove_orphans({d.doc_id for d in documentos})
        return reporte

    @staticmethod
    def _reporte_secciones(doc: LoadedDocument, paginas: list[PageText], chunks: list[Chunk]) -> list[SectionReport]:
        reportes = []
        for sec in sorted([*doc.sections, *doc.excluded_sections], key=lambda s: s.desde):
            de_la_norma = [c for c in chunks if c.metadata.norma == sec.norma] if sec.incluir else []
            reportes.append(
                SectionReport(
                    norma=sec.norma,
                    desde=sec.desde,
                    hasta=sec.hasta,
                    incluida=sec.incluir,
                    paginas=sum(1 for p in paginas if p.norma == sec.norma) if sec.incluir else len(sec.paginas),
                    chunks=len(de_la_norma),
                    tokens=sum(c.metadata.token_count for c in de_la_norma),
                    nota=sec.nota,
                )
            )
        return reportes

    async def _sync_document(
        self, doc: LoadedDocument, paginas: list[PageText], chunks: list[Chunk], info: DocumentReport
    ) -> None:
        assert self.store is not None and self.embedder is not None  # noqa: S101 - verificado en run()
        guardados = await self.store.get_hashes([c.id for c in chunks])
        a_embeber = [c for c in chunks if guardados.get(c.id) != c.metadata.content_hash]
        vigentes = {c.id for c in chunks}
        obsoletos = [i for i in await self.store.list_ids(doc.doc_id) if i not in vigentes]

        if a_embeber:
            vectores = await self.embedder.embed_documents([c.text for c in a_embeber])
            await self.store.upsert(a_embeber, vectores)
        if obsoletos:
            await self.store.delete(obsoletos)
        info.embedded, info.unchanged, info.deleted = len(a_embeber), len(chunks) - len(a_embeber), len(obsoletos)

        titulo = doc.metadata.objeto if doc.metadata else None
        await self.registry.save_document(
            DocumentInfo(
                doc_id=doc.doc_id,
                doc_type=doc.doc_type,
                source_file=doc.path.name,
                pages=doc.total_pages,
                chunks=len(chunks),
                title=titulo,
                organismo=info.organismo,
                numero_proceso=info.numero_proceso,
                skipped_pages=doc.empty_pages,
                sections=doc.sections,
            ),
            {p.page: p.text for p in paginas},
        )
        logger.info(
            "%s: %d chunks (%d embebidos, %d sin cambios, %d borrados)",
            doc.doc_id,
            len(chunks),
            info.embedded,
            info.unchanged,
            info.deleted,
        )

    async def _remove_orphans(self, presentes: set[str]) -> list[str]:
        """Documentos que estaban indexados pero ya no están en disco: se quitan del índice y del registro."""
        assert self.store is not None  # noqa: S101
        huerfanos = [d.doc_id for d in await self.registry.list_documents() if d.doc_id not in presentes]
        for doc_id in huerfanos:
            await self.store.delete(await self.store.list_ids(doc_id))
            await self.registry.remove_document(doc_id)
            logger.warning("Documento '%s' ya no está en data/raw: se quitó del índice.", doc_id)
        return huerfanos
