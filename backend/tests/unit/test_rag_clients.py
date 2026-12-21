"""Clientes externos simulados: embeddings de Voyage, Pinecone y reintentos con backoff."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest

from backend.core.config import Settings
from backend.core.errors import ConfigError, EmbeddingError
from backend.core.retry import is_retryable, with_retries
from backend.rag.embeddings import VoyageEmbedder
from backend.rag.models import Chunk, ChunkMetadata, SearchFilters
from backend.rag.vector_store import PineconeVectorStore, create_vector_store


# --- Reintentos ---------------------------------------------------------------------------
class ErrorHTTP(Exception):
    def __init__(self, status: int) -> None:
        self.status_code = status


@pytest.fixture
def sin_esperas(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    esperas: list[float] = []

    async def dormir(segundos: float) -> None:
        esperas.append(segundos)

    monkeypatch.setattr(asyncio, "sleep", dormir)
    return esperas


async def test_reintenta_429_con_backoff(sin_esperas: list[float]) -> None:
    intentos = 0

    async def operacion() -> str:
        nonlocal intentos
        intentos += 1
        if intentos < 3:
            raise ErrorHTTP(429)
        return "ok"

    assert await with_retries(operacion, descripcion="prueba") == "ok"
    assert intentos == 3 and len(sin_esperas) == 2 and sin_esperas[1] > sin_esperas[0]


async def test_no_reintenta_401(sin_esperas: list[float]) -> None:
    async def operacion() -> None:
        raise ErrorHTTP(401)

    with pytest.raises(ErrorHTTP):
        await with_retries(operacion, descripcion="prueba")
    assert sin_esperas == []


@pytest.mark.parametrize(
    ("exc", "esperado"),
    [(ErrorHTTP(503), True), (ErrorHTTP(400), False), (TimeoutError(), True), (ValueError(), False)],
)
def test_is_retryable(exc: Exception, esperado: bool) -> None:
    assert is_retryable(exc) is esperado


# --- Voyage ----------------------------------------------------------------------------------
class ClienteVoyageFalso:
    def __init__(self, **kwargs: Any) -> None:
        self.llamadas: list[dict[str, Any]] = []
        self.fallar_con: Exception | None = None

    async def embed(self, textos: list[str], **kwargs: Any) -> Any:
        if self.fallar_con:
            raise self.fallar_con
        self.llamadas.append({"n": len(textos), **kwargs})
        return SimpleNamespace(
            embeddings=[[0.1] * kwargs["output_dimension"] for _ in textos], total_tokens=7 * len(textos)
        )


@pytest.fixture
def voyage(monkeypatch: pytest.MonkeyPatch) -> ClienteVoyageFalso:
    import voyageai

    cliente = ClienteVoyageFalso()
    monkeypatch.setattr(voyageai, "AsyncClient", lambda **kw: cliente)
    return cliente


def test_voyage_exige_key(settings: Settings) -> None:
    with pytest.raises(ConfigError, match="VOYAGE_API_KEY"):
        VoyageEmbedder(settings)


async def test_voyage_input_type_y_lotes(make_settings: Callable[..., Settings], voyage: ClienteVoyageFalso) -> None:
    embedder = VoyageEmbedder(make_settings(voyage_api_key="pa-test", embedding_batch_size=2, embedding_dimension=8))
    vectores = await embedder.embed_documents(["a", "b", "c"])
    assert len(vectores) == 3 and len(vectores[0]) == 8
    assert [(c["n"], c["input_type"]) for c in voyage.llamadas] == [(2, "document"), (1, "document")]
    assert voyage.llamadas[0]["model"] == "voyage-4"
    await embedder.embed_query("¿qué garantía piden?")
    assert voyage.llamadas[-1]["input_type"] == "query"
    assert embedder.total_tokens == 28


async def test_voyage_error_se_traduce(
    make_settings: Callable[..., Settings], voyage: ClienteVoyageFalso, sin_esperas: list[float]
) -> None:
    voyage.fallar_con = ErrorHTTP(401)
    with pytest.raises(EmbeddingError):
        await VoyageEmbedder(make_settings(voyage_api_key="pa-test")).embed_query("x")


# --- Pinecone ---------------------------------------------------------------------------------
class IndicePineconeFalso:
    def __init__(self, dimension: int) -> None:
        self.dimension = dimension
        self.vectores: dict[str, dict[str, Any]] = {}

    def describe_index_stats(self) -> dict[str, Any]:
        return {"dimension": self.dimension, "namespaces": {"ns": {"vector_count": len(self.vectores)}}}

    def list(self, namespace: str, limit: int | None = None) -> Any:
        ids = sorted(self.vectores)
        yield ids[:limit] if limit else ids

    def fetch(self, ids: list[str], namespace: str) -> Any:
        return SimpleNamespace(
            vectors={i: SimpleNamespace(metadata=self.vectores[i]["metadata"]) for i in ids if i in self.vectores}
        )

    def upsert(self, vectors: list[dict[str, Any]], namespace: str) -> None:
        for v in vectors:
            self.vectores[v["id"]] = v

    def delete(self, ids: list[str], namespace: str) -> None:
        for i in ids:
            self.vectores.pop(i, None)

    def query(self, vector: list[float], top_k: int, filter: Any, include_metadata: bool, namespace: str) -> Any:
        filtros = SearchFilters(**{k: v["$eq"] for k, v in (filter or {}).items()})
        hits = [v for v in self.vectores.values() if filtros.matches(v["metadata"])][:top_k]
        return SimpleNamespace(
            matches=[SimpleNamespace(id=h["id"], metadata=dict(h["metadata"]), score=0.9) for h in hits]
        )


def _chunk(i: int, doc_type: str = "pliego") -> Chunk:
    meta = ChunkMetadata(
        doc_id=f"doc-{i}",
        doc_type=doc_type,
        source_file="x.pdf",
        page=1,
        chunk_index=0,  # type: ignore[arg-type]
        token_count=3,
        content_hash=f"h{i}",
    )
    return Chunk(id=f"id{i}", text=f"texto {i}", metadata=meta)


async def test_pinecone_valida_dimension_y_opera(make_settings: Callable[..., Settings]) -> None:
    s = make_settings(
        vector_store="pinecone", pinecone_index="licitaciones", pinecone_namespace="ns", embedding_dimension=4
    )
    with pytest.raises(ConfigError, match="dimensión"):
        await PineconeVectorStore(s, index=IndicePineconeFalso(1024)).ensure(
            embedding_model="voyage-4", dimension=4, create=True
        )
    indice = IndicePineconeFalso(4)
    store = PineconeVectorStore(s, index=indice)
    await store.ensure(embedding_model="voyage-4", dimension=4, create=True)
    await store.upsert([_chunk(1), _chunk(2, "normativa")], [[1.0] * 4, [0.5] * 4])
    assert indice.vectores["id1"]["metadata"]["embedding_model"] == "voyage-4"
    assert await store.count() == 2
    assert await store.get_hashes(["id1", "nada"]) == {"id1": "h1"}
    hits = await store.query([1.0] * 4, 5, SearchFilters(doc_type="normativa"))
    assert [h.id for h in hits] == ["id2"] and hits[0].text == "texto 2" and "text" not in hits[0].metadata
    assert [c.id for c in await store.all_chunks(SearchFilters(doc_id="doc-1"))] == ["id1"]
    # Un índice escrito con otro modelo se rechaza.
    with pytest.raises(ConfigError, match="reindex"):
        await PineconeVectorStore(s, index=indice).ensure(embedding_model="voyage-4-large", dimension=4, create=False)
    await store.reset()
    assert await store.count() == 0


def test_fabrica_de_vector_store(make_settings: Callable[..., Settings]) -> None:
    assert create_vector_store(make_settings()).name == "chroma"
    assert create_vector_store(make_settings(vector_store="pinecone", pinecone_index="i")).name == "pinecone"
