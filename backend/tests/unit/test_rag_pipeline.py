"""Loaders, ingesta idempotente, registro, vector stores y recuperador híbrido (sin red ni keys)."""

from __future__ import annotations

import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from backend.core.config import Settings
from backend.core.errors import ConfigError, NotFoundError, VectorStoreError
from backend.rag.hybrid_retriever import HybridRetriever
from backend.rag.indexer import Indexer
from backend.rag.loaders import load_document, load_pliegos_metadata, slugify_doc_id
from backend.rag.models import RetrievedChunk, SearchFilters
from backend.rag.registry import DocumentRegistry
from backend.rag.reranker import VoyageReranker
from backend.rag.vector_store import ChromaVectorStore, InMemoryVectorStore
from backend.tests.conftest import FIXTURES_DIR
from backend.tests.rag_fakes import FakeEmbedder, make_pdf


@pytest.fixture
def rag_settings(make_settings: Callable[..., Settings], tmp_path: Path) -> Settings:
    datos = tmp_path / "data"
    shutil.copytree(FIXTURES_DIR / "raw", datos / "raw")
    return make_settings(data_dir=datos, registry_dir=tmp_path / "registry", embedding_dimension=256)


@pytest.fixture
def embedder() -> FakeEmbedder:
    return FakeEmbedder(dimension=256)


@pytest.fixture
async def indexado(rag_settings: Settings, embedder: FakeEmbedder) -> tuple[InMemoryVectorStore, Indexer]:
    store = InMemoryVectorStore()
    indexer = Indexer(rag_settings, store=store, embedder=embedder)
    await indexer.run()
    return store, indexer


# --- Loaders ------------------------------------------------------------------------------
async def test_metadata_csv_valida_filas(caplog: pytest.LogCaptureFixture) -> None:
    meta = await load_pliegos_metadata(FIXTURES_DIR / "raw" / "pliegos" / "metadata.csv")
    assert set(meta) == {"pliego-demo-001"}
    assert meta["pliego-demo-001"].numero_proceso == "99-0001-LPU26"
    assert meta["pliego-demo-001"].monto_estimado == 1_200_000_000
    assert "fila 3 ignorada" in caplog.text


async def test_metadata_csv_inexistente_no_rompe(tmp_path: Path) -> None:
    assert await load_pliegos_metadata(tmp_path / "no-existe.csv") == {}


async def test_pdf_por_pagina_y_pagina_sin_texto(tmp_path: Path) -> None:
    pdf = make_pdf(
        tmp_path / "Pliego ANSES 12-2026.pdf",
        [
            "CLAUSULA 1. OBJETO\nServicio de mesa de ayuda para 3000 puestos de trabajo.",
            "",
            "Garantia de 5% del total de la oferta.",
        ],
    )
    doc = await load_document(pdf, "pliego", min_chars_per_page=20)
    assert doc.doc_id == "pliego-anses-12-2026"
    assert doc.total_pages == 3 and doc.empty_pages == [2]
    assert [p.page for p in doc.pages] == [1, 3]
    assert "mesa de ayuda" in doc.pages[0].text


async def test_pdf_escaneado_se_saltea_con_warning(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    pdf = make_pdf(tmp_path / "escaneado.pdf", ["", "", "x"])
    doc = await load_document(pdf, "pliego", min_chars_per_page=40)
    assert doc.skipped and "escaneado" in (doc.skipped_reason or "")
    assert "OCR" in caplog.text


async def test_archivo_corrupto_se_saltea(tmp_path: Path) -> None:
    roto = tmp_path / "roto.pdf"
    roto.write_bytes(b"esto no es un pdf")
    doc = await load_document(roto, "normativa", min_chars_per_page=10)
    assert doc.skipped and "no se pudo leer" in (doc.skipped_reason or "")


def test_slugify_doc_id() -> None:
    assert slugify_doc_id("Decreto 1030/2016 (texto ordenado)") == "decreto-1030-2016-texto-ordenado"


# --- Ingesta --------------------------------------------------------------------------------
async def test_dry_run_no_embebe_ni_escribe(rag_settings: Settings) -> None:
    reporte = await Indexer(rag_settings).run(dry_run=True)
    assert {d.doc_id for d in reporte.indexed} == {"pliego-demo-001", "reglamento-demo"}
    pliego = next(d for d in reporte.indexed if d.doc_id == "pliego-demo-001")
    assert pliego.organismo == "Ministerio de Prueba" and pliego.chunks > 0 and pliego.max_chunk_tokens <= 600
    assert reporte.totals()["embebidos"] == 0
    assert not rag_settings.registry_dir.exists()


async def test_ingesta_idempotente(indexado: tuple[InMemoryVectorStore, Indexer], embedder: FakeEmbedder) -> None:
    store, indexer = indexado
    total = await store.count()
    llamadas = len(embedder.calls)
    segunda = await indexer.run()
    assert await store.count() == total
    assert segunda.totals()["embebidos"] == 0 and segunda.totals()["sin_cambios"] == total
    assert len(embedder.calls) == llamadas  # cero llamadas a Voyage en la segunda corrida


async def test_ingesta_incremental_y_huerfanos(
    indexado: tuple[InMemoryVectorStore, Indexer], rag_settings: Settings
) -> None:
    store, indexer = indexado
    pliego = rag_settings.pliegos_dir / "pliego-demo-001.txt"
    pliego.write_text(
        pliego.read_text(encoding="utf-8").replace("60 días corridos", "90 días corridos"), encoding="utf-8"
    )
    (rag_settings.normativa_dir / "reglamento-demo.txt").unlink()

    reporte = await indexer.run()
    doc = next(d for d in reporte.indexed if d.doc_id == "pliego-demo-001")
    assert doc.embedded == 1 and doc.unchanged == doc.chunks - 1
    assert reporte.removed_documents == ["reglamento-demo"]
    assert await store.list_ids("reglamento-demo") == []
    assert [d.doc_id for d in await indexer.registry.list_documents()] == ["pliego-demo-001"]


async def test_reindex_y_modelo_distinto(indexado: tuple[InMemoryVectorStore, Indexer], rag_settings: Settings) -> None:
    store, _ = indexado
    with pytest.raises(ConfigError, match="reindex"):
        await store.ensure(embedding_model="voyage-4-large", dimension=256, create=False)
    with pytest.raises(ConfigError, match="dimensión"):
        await store.ensure(embedding_model="voyage-4", dimension=1024, create=False)
    reporte = await Indexer(rag_settings, store=store, embedder=FakeEmbedder(dimension=256)).run(reindex=True)
    assert reporte.totals()["embebidos"] == await store.count()


async def test_registro_sirve_paginas_limpias(indexado: tuple[InMemoryVectorStore, Indexer]) -> None:
    _, indexer = indexado
    pagina = await indexer.registry.get_page("pliego-demo-001", 2)
    assert "5% del monto total de la oferta" in pagina and "Página 2 de 4" not in pagina
    info = await indexer.registry.get_document("pliego-demo-001")
    assert info.title == "Mesa de ayuda para 2.500 puestos" and info.pages == 4
    with pytest.raises(NotFoundError):
        await indexer.registry.get_page("pliego-demo-001", 99)
    with pytest.raises(NotFoundError):
        await DocumentRegistry(Path("no-existe")).get_document("x")


# --- Recuperador híbrido ----------------------------------------------------------------------
@pytest.fixture
async def retriever(
    indexado: tuple[InMemoryVectorStore, Indexer], embedder: FakeEmbedder, rag_settings: Settings
) -> HybridRetriever:
    return HybridRetriever(indexado[0], embedder, rag_settings)


async def test_bm25_encuentra_el_articulo_exacto(retriever: HybridRetriever) -> None:
    resultados = await retriever.search("Art. 73", mode="bm25")
    assert resultados[0].doc_id == "reglamento-demo" and resultados[0].page == 1
    assert "ARTÍCULO 73" in (resultados[0].metadata.get("section") or "")


async def test_vector_encuentra_la_parafrasis(retriever: HybridRetriever) -> None:
    # "quejarme" no aparece en ningún documento: BM25 no puede, el vectorial sí (sinónimo).
    assert await retriever.search("quejarme", mode="bm25") == []
    resultados = await retriever.search("quejarme del dictamen", mode="vector")
    assert resultados[0].doc_id == "reglamento-demo"


async def test_hibrido_combina_y_registra_procedencia(retriever: HybridRetriever) -> None:
    resultados = await retriever.search("¿En qué plazo se puede impugnar el dictamen de evaluación?", mode="hybrid")
    assert len(resultados) <= 5
    assert resultados[0].etiqueta == "[reglamento-demo p.1]"
    assert set(resultados[0].retrievers) == {"bm25", "vector"}  # lo trajeron los dos: sube en el RRF
    assert [r.score for r in resultados] == sorted((r.score for r in resultados), reverse=True)
    assert len({r.chunk_id for r in resultados}) == len(resultados)


async def test_filtros_de_metadatos(retriever: HybridRetriever) -> None:
    solo_pliegos = await retriever.search("garantía 5%", filters=SearchFilters(doc_type="pliego"))
    assert solo_pliegos and all(r.metadata["doc_type"] == "pliego" for r in solo_pliegos)
    un_doc = await retriever.search("garantía", filters=SearchFilters(doc_id="reglamento-demo"), k=2)
    assert len(un_doc) <= 2 and all(r.doc_id == "reglamento-demo" for r in un_doc)


async def test_vector_store_caido_propaga_el_error(retriever: HybridRetriever) -> None:
    await retriever.bm25_index()
    retriever.store.fail_with = ConnectionError("chroma caído")  # type: ignore[attr-defined]
    with pytest.raises(VectorStoreError):
        await retriever.search("garantía de oferta")


async def test_reranker_reordena_y_degrada_si_falla(rag_settings: Settings) -> None:
    candidatos = [
        RetrievedChunk(chunk_id=f"c{i}", text=f"texto {i}", metadata={"doc_id": "d", "page": 1}, score=0.1)
        for i in range(3)
    ]

    class Resultado:
        def __init__(self, index: int, score: float) -> None:
            self.index, self.relevance_score = index, score

    class ClienteFalso:
        fallar = False

        async def rerank(self, query: str, docs: list[str], **kwargs: Any) -> Any:
            if self.fallar:
                raise ValueError("caído")
            return type("R", (), {"results": [Resultado(2, 0.9), Resultado(0, 0.4)]})()

    cliente = ClienteFalso()
    reranker = VoyageReranker(rag_settings, client=cliente)
    ordenados = await reranker.rerank("q", candidatos, top_k=2)
    assert [c.chunk_id for c in ordenados] == ["c2", "c0"] and ordenados[0].reranked
    cliente.fallar = True
    assert [c.chunk_id for c in await reranker.rerank("q", candidatos, top_k=2)] == ["c0", "c1"]


# --- Chroma real (local, en un directorio temporal) ------------------------------------------
async def test_chroma_persiste_filtra_y_valida_modelo(rag_settings: Settings, tmp_path: Path) -> None:
    store = ChromaVectorStore(tmp_path / "chroma", "prueba")
    with pytest.raises(ConfigError, match="ingest"):
        await store.ensure(embedding_model="voyage-4", dimension=256, create=False)
    indexer = Indexer(rag_settings, store=store, embedder=FakeEmbedder(dimension=256))
    await indexer.run()
    total = await store.count()
    assert total > 0

    reabierto = ChromaVectorStore(tmp_path / "chroma", "prueba")  # otro proceso, mismo disco
    await reabierto.ensure(embedding_model="voyage-4", dimension=256, create=False)
    assert await reabierto.count() == total
    with pytest.raises(ConfigError):
        await ChromaVectorStore(tmp_path / "chroma", "prueba").ensure(
            embedding_model="voyage-4-lite", dimension=256, create=False
        )

    retriever = HybridRetriever(reabierto, FakeEmbedder(dimension=256), rag_settings)
    resultados = await retriever.search(
        "garantía de mantenimiento de la oferta", filters=SearchFilters(doc_type="pliego")
    )
    assert resultados and all(r.metadata["doc_type"] == "pliego" for r in resultados)
    assert (await reabierto.healthcheck())[0]

    await reabierto.reset()
    with pytest.raises(ConfigError):
        await reabierto.ensure(embedding_model="voyage-4", dimension=256, create=False)


async def test_hybrid_rerank_recibe_los_candidatos_configurados(
    indexado: tuple[InMemoryVectorStore, Indexer],
    embedder: FakeEmbedder,
    make_settings: Callable[..., Settings],
    rag_settings: Settings,
) -> None:
    recibidos: list[int] = []

    class RerankerEspia:
        async def rerank(self, query: str, candidatos: list[RetrievedChunk], top_k: int) -> list[RetrievedChunk]:
            recibidos.append(len(candidatos))
            return list(reversed(candidatos))[:top_k]

    settings = rag_settings.model_copy(update={"rerank_candidates": 8, "retrieval_fetch_k": 20})
    retriever = HybridRetriever(indexado[0], embedder, settings, RerankerEspia())
    resultados = await retriever.search("garantía de impugnación del dictamen", mode="hybrid_rerank", k=3)
    total = await indexado[0].count()
    assert recibidos == [min(8, total)]  # recibe RERANK_CANDIDATES, no solo k
    assert len(resultados) == 3

    with pytest.raises(ConfigError, match="reranker"):
        await HybridRetriever(indexado[0], embedder, settings).search("garantía", mode="hybrid_rerank")


async def test_modo_por_defecto_sale_de_la_config(
    indexado: tuple[InMemoryVectorStore, Indexer], embedder: FakeEmbedder, rag_settings: Settings
) -> None:
    retriever = HybridRetriever(indexado[0], embedder, rag_settings.model_copy(update={"retrieval_mode": "bm25"}))
    resultados = await retriever.search("Art. 73")
    assert resultados and resultados[0].retrievers == ["bm25"]
