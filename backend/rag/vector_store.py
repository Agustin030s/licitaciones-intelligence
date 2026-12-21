"""Vector store detrás de una interfaz (ADR 0001): Chroma por defecto, Pinecone opcional, memoria para tests.

Contrato común:
- Toda la E/S es async. Chroma y el SDK de Pinecone son síncronos: se envuelven
  con `asyncio.to_thread`, y Chroma además se serializa con un lock (en el M6
  aprendí que `PersistentClient` falla si dos hilos lo usan a la vez).
- `ensure()` valida que el modelo de embeddings y la DIMENSIÓN guardados en el índice
  coincidan con los configurados. Mezclar vectores de modelos distintos da
  resultados sin sentido y sin error visible: se prefiere fallar fuerte.
- Los textos se guardan junto a los vectores: el BM25 se construye desde acá, así
  los dos recuperadores ven exactamente el mismo corpus.
"""

from __future__ import annotations

import asyncio
import math
import threading
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, Protocol, TypeVar, runtime_checkable

from backend.core.config import Settings
from backend.core.errors import ConfigError, VectorStoreError
from backend.rag.models import Chunk, SearchFilters

T = TypeVar("T")
REINDEX_HINT = "Reindexá con: python scripts/ingest.py --reindex"


@dataclass(frozen=True)
class StoredChunk:
    id: str
    text: str
    metadata: dict[str, Any]
    score: float = 0.0


@runtime_checkable
class VectorStore(Protocol):
    name: str

    async def ensure(self, *, embedding_model: str, dimension: int, create: bool) -> None: ...
    async def upsert(self, chunks: list[Chunk], vectors: list[list[float]]) -> None: ...
    async def get_hashes(self, ids: list[str]) -> dict[str, str]: ...
    async def list_ids(self, doc_id: str | None = None) -> list[str]: ...
    async def delete(self, ids: list[str]) -> None: ...
    async def query(self, vector: list[float], k: int, filters: SearchFilters | None = None) -> list[StoredChunk]: ...
    async def all_chunks(self, filters: SearchFilters | None = None) -> list[StoredChunk]: ...
    async def count(self) -> int: ...
    async def reset(self) -> None: ...
    async def healthcheck(self) -> tuple[bool, str]: ...


def _check_compat(guardado_modelo: Any, guardada_dim: Any, modelo: str, dimension: int, donde: str) -> None:
    if guardado_modelo is not None and guardado_modelo != modelo:
        raise ConfigError(f"{donde} se indexó con '{guardado_modelo}' pero EMBEDDING_MODEL='{modelo}'. {REINDEX_HINT}")
    if guardada_dim is not None and int(guardada_dim) != dimension:
        raise ConfigError(
            f"{donde} tiene dimensión {guardada_dim} pero el modelo usa {dimension} "
            f"(EMBEDDING_DIMENSION). {REINDEX_HINT}"
        )


# ---------------------------------------------------------------------------
# En memoria (tests y demos sin disco)
# ---------------------------------------------------------------------------
def _coseno(a: list[float], b: list[float]) -> float:
    num = sum(x * y for x, y in zip(a, b, strict=True))
    den = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return num / den if den else 0.0


class InMemoryVectorStore:
    name = "memory"

    def __init__(self) -> None:
        self._datos: dict[str, tuple[list[float], str, dict[str, Any]]] = {}
        self._meta: dict[str, Any] | None = None
        self.fail_with: Exception | None = None  # para simular un vector store caído

    def _check(self) -> None:
        if self.fail_with is not None:
            raise VectorStoreError(f"Vector store no disponible ({type(self.fail_with).__name__}).")

    async def ensure(self, *, embedding_model: str, dimension: int, create: bool) -> None:
        if self._meta is None:
            if not create:
                raise ConfigError("El índice no existe. Corré antes: python scripts/ingest.py")
            self._meta = {"embedding_model": embedding_model, "dimension": dimension}
            return
        _check_compat(self._meta["embedding_model"], self._meta["dimension"], embedding_model, dimension, "El índice")

    async def upsert(self, chunks: list[Chunk], vectors: list[list[float]]) -> None:
        self._check()
        for chunk, vector in zip(chunks, vectors, strict=True):
            self._datos[chunk.id] = (vector, chunk.text, chunk.metadata.to_store())

    async def get_hashes(self, ids: list[str]) -> dict[str, str]:
        return {i: str(self._datos[i][2].get("content_hash")) for i in ids if i in self._datos}

    async def list_ids(self, doc_id: str | None = None) -> list[str]:
        return [i for i, (_, _, m) in self._datos.items() if doc_id is None or m.get("doc_id") == doc_id]

    async def delete(self, ids: list[str]) -> None:
        for i in ids:
            self._datos.pop(i, None)

    async def query(self, vector: list[float], k: int, filters: SearchFilters | None = None) -> list[StoredChunk]:
        self._check()
        filtros = filters or SearchFilters()
        candidatos = [
            StoredChunk(i, texto, meta, _coseno(vector, v))
            for i, (v, texto, meta) in self._datos.items()
            if filtros.matches(meta)
        ]
        return sorted(candidatos, key=lambda c: c.score, reverse=True)[:k]

    async def all_chunks(self, filters: SearchFilters | None = None) -> list[StoredChunk]:
        self._check()
        filtros = filters or SearchFilters()
        return [StoredChunk(i, t, m) for i, (_, t, m) in sorted(self._datos.items()) if filtros.matches(m)]

    async def count(self) -> int:
        return len(self._datos)

    async def reset(self) -> None:
        self._datos.clear()
        self._meta = None

    async def healthcheck(self) -> tuple[bool, str]:
        return (self.fail_with is None, f"{len(self._datos)} chunks en memoria")


# ---------------------------------------------------------------------------
# Chroma (por defecto)
# ---------------------------------------------------------------------------
def _where(filters: SearchFilters | None) -> dict[str, Any] | None:
    condiciones = [{k: {"$eq": v}} for k, v in (filters.as_dict() if filters else {}).items()]
    if not condiciones:
        return None
    return condiciones[0] if len(condiciones) == 1 else {"$and": condiciones}


class ChromaVectorStore:
    name = "chroma"

    def __init__(self, path: Path, collection: str) -> None:
        self.path = path
        self.collection_name = collection
        self._lock = threading.Lock()
        self._client: Any = None
        self._collection: Any = None

    async def _run(self, funcion: Callable[[], T]) -> T:
        def protegido() -> T:
            with self._lock:
                return funcion()

        try:
            return await asyncio.to_thread(protegido)
        except (ConfigError, VectorStoreError):
            raise
        except Exception as exc:
            raise VectorStoreError(f"Chroma falló ({type(exc).__name__}: {exc})") from exc

    def _cliente(self) -> Any:
        if self._client is None:
            import chromadb
            from chromadb.config import Settings as ChromaSettings

            self.path.mkdir(parents=True, exist_ok=True)
            self._client = chromadb.PersistentClient(
                path=str(self.path), settings=ChromaSettings(anonymized_telemetry=False)
            )
        return self._client

    def _coleccion(self) -> Any:
        if self._collection is None:
            raise ConfigError("El vector store no está inicializado: llamá a ensure() primero.")
        return self._collection

    async def ensure(self, *, embedding_model: str, dimension: int, create: bool) -> None:
        def abrir() -> Any:
            cliente = self._cliente()
            existentes = {c.name for c in cliente.list_collections()}
            if self.collection_name not in existentes:
                if not create:
                    raise ConfigError(
                        f"No existe la colección '{self.collection_name}' en {self.path}. "
                        "Corré antes: python scripts/ingest.py"
                    )
                # embedding_function=None: los vectores los calcula Voyage. Sin esto Chroma
                # descargaría su modelo ONNX por defecto (y lo usaría en silencio).
                return cliente.create_collection(
                    self.collection_name,
                    embedding_function=None,
                    configuration={"hnsw": {"space": "cosine"}},
                    metadata={"embedding_model": embedding_model, "dimension": dimension},
                )
            coleccion = cliente.get_collection(self.collection_name, embedding_function=None)
            meta = coleccion.metadata or {}
            _check_compat(
                meta.get("embedding_model"),
                meta.get("dimension"),
                embedding_model,
                dimension,
                f"La colección '{self.collection_name}'",
            )
            return coleccion

        self._collection = await self._run(abrir)

    async def upsert(self, chunks: list[Chunk], vectors: list[list[float]]) -> None:
        if not chunks:
            return
        await self._run(
            lambda: self._coleccion().upsert(
                ids=[c.id for c in chunks],
                embeddings=vectors,
                documents=[c.text for c in chunks],
                metadatas=[c.metadata.to_store() for c in chunks],
            )
        )

    async def get_hashes(self, ids: list[str]) -> dict[str, str]:
        if not ids:
            return {}
        r = await self._run(lambda: self._coleccion().get(ids=ids, include=["metadatas"]))
        return {i: str((m or {}).get("content_hash")) for i, m in zip(r["ids"], r["metadatas"], strict=True)}

    async def list_ids(self, doc_id: str | None = None) -> list[str]:
        where = {"doc_id": {"$eq": doc_id}} if doc_id else None
        r = await self._run(lambda: self._coleccion().get(where=where, include=[]))
        return list(r["ids"])

    async def delete(self, ids: list[str]) -> None:
        if ids:
            await self._run(lambda: self._coleccion().delete(ids=ids))

    async def query(self, vector: list[float], k: int, filters: SearchFilters | None = None) -> list[StoredChunk]:
        r = await self._run(
            lambda: self._coleccion().query(
                query_embeddings=[vector],
                n_results=k,
                where=_where(filters),
                include=["documents", "metadatas", "distances"],
            )
        )
        return [
            StoredChunk(i, d or "", dict(m or {}), 1.0 - float(dist))  # distancia coseno -> similitud
            for i, d, m, dist in zip(r["ids"][0], r["documents"][0], r["metadatas"][0], r["distances"][0], strict=True)
        ]

    async def all_chunks(self, filters: SearchFilters | None = None) -> list[StoredChunk]:
        r = await self._run(lambda: self._coleccion().get(where=_where(filters), include=["documents", "metadatas"]))
        filas = zip(r["ids"], r["documents"], r["metadatas"], strict=True)
        return sorted((StoredChunk(i, d or "", dict(m or {})) for i, d, m in filas), key=lambda c: c.id)

    async def count(self) -> int:
        return int(await self._run(lambda: self._coleccion().count()))

    async def reset(self) -> None:
        def borrar() -> None:
            cliente = self._cliente()
            if self.collection_name in {c.name for c in cliente.list_collections()}:
                cliente.delete_collection(self.collection_name)

        await self._run(borrar)
        self._collection = None

    async def healthcheck(self) -> tuple[bool, str]:
        try:
            return True, f"colección '{self.collection_name}': {await self.count()} chunks"
        except Exception as exc:
            return False, f"{type(exc).__name__}: {exc}"


# ---------------------------------------------------------------------------
# Pinecone (opcional: VECTOR_STORE=pinecone)
# ---------------------------------------------------------------------------
class PineconeVectorStore:
    """SDK oficial `pinecone` (sin langchain-pinecone, que exige pinecone<8: hallazgo de la pre-entrega 4).

    Pinecone no guarda metadatos por índice: el modelo de embeddings se escribe en
    cada vector y `ensure()` lo compara contra una muestra.
    """

    name = "pinecone"

    def __init__(self, settings: Settings, index: Any | None = None) -> None:
        self.namespace = settings.pinecone_namespace
        self.index_name = settings.pinecone_index or ""
        self._index = index
        self._api_key = settings.pinecone_api_key
        self._bm25_cache: list[StoredChunk] | None = None
        self._modelo = settings.embedding_model

    def _idx(self) -> Any:
        if self._index is None:
            if self._api_key is None:
                raise ConfigError("VECTOR_STORE=pinecone requiere PINECONE_API_KEY.")
            from pinecone import Pinecone

            pc = Pinecone(api_key=self._api_key.get_secret_value())
            if not pc.has_index(self.index_name):
                raise ConfigError(f"No existe el índice de Pinecone '{self.index_name}'. Crealo (dimensión, coseno).")
            self._index = pc.Index(self.index_name)
        return self._index

    async def _run(self, funcion: Callable[[], T]) -> T:
        try:
            return await asyncio.to_thread(funcion)
        except (ConfigError, VectorStoreError):
            raise
        except Exception as exc:
            raise VectorStoreError(f"Pinecone falló ({type(exc).__name__})") from exc

    async def ensure(self, *, embedding_model: str, dimension: int, create: bool) -> None:
        def validar() -> None:
            idx = self._idx()
            stats = idx.describe_index_stats()
            _check_compat(None, stats["dimension"], embedding_model, dimension, f"El índice '{self.index_name}'")
            ids: list[str] = next(iter(idx.list(namespace=self.namespace, limit=1)), [])
            if ids:
                muestra = idx.fetch(ids=list(ids)[:1], namespace=self.namespace).vectors
                meta = next(iter(muestra.values())).metadata or {}
                _check_compat(meta.get("embedding_model"), None, embedding_model, dimension, f"'{self.index_name}'")

        await self._run(validar)
        self._modelo = embedding_model

    async def upsert(self, chunks: list[Chunk], vectors: list[list[float]]) -> None:
        registros = [
            {
                "id": c.id,
                "values": v,
                "metadata": {**c.metadata.to_store(), "text": c.text, "embedding_model": self._modelo},
            }
            for c, v in zip(chunks, vectors, strict=True)
        ]
        for inicio in range(0, len(registros), 100):
            await self._run(partial(self._upsert_lote, registros[inicio : inicio + 100]))
        self._bm25_cache = None

    def _upsert_lote(self, lote: list[dict[str, Any]]) -> None:
        self._idx().upsert(vectors=lote, namespace=self.namespace)

    async def get_hashes(self, ids: list[str]) -> dict[str, str]:
        if not ids:
            return {}
        r = await self._run(lambda: self._idx().fetch(ids=ids, namespace=self.namespace))
        return {i: str((v.metadata or {}).get("content_hash")) for i, v in r.vectors.items()}

    async def list_ids(self, doc_id: str | None = None) -> list[str]:
        def listar() -> list[str]:
            ids = [i for pagina in self._idx().list(namespace=self.namespace) for i in pagina]
            return ids

        ids = await self._run(listar)
        if doc_id is None:
            return ids
        return [c.id for c in await self.all_chunks(SearchFilters(doc_id=doc_id))]

    async def delete(self, ids: list[str]) -> None:
        if ids:
            await self._run(lambda: self._idx().delete(ids=ids, namespace=self.namespace))
            self._bm25_cache = None

    async def query(self, vector: list[float], k: int, filters: SearchFilters | None = None) -> list[StoredChunk]:
        filtro = {k_: {"$eq": v} for k_, v in (filters.as_dict() if filters else {}).items()} or None
        r = await self._run(
            lambda: self._idx().query(
                vector=vector, top_k=k, filter=filtro, include_metadata=True, namespace=self.namespace
            )
        )
        resultado = []
        for match in r.matches:
            meta = dict(match.metadata or {})
            resultado.append(StoredChunk(match.id, str(meta.pop("text", "")), meta, float(match.score)))
        return resultado

    async def all_chunks(self, filters: SearchFilters | None = None) -> list[StoredChunk]:
        if self._bm25_cache is None:
            ids = await self.list_ids()

            def traer() -> list[StoredChunk]:
                todos = []
                for inicio in range(0, len(ids), 100):
                    r = self._idx().fetch(ids=ids[inicio : inicio + 100], namespace=self.namespace)
                    for i, v in r.vectors.items():
                        meta = dict(v.metadata or {})
                        todos.append(StoredChunk(i, str(meta.pop("text", "")), meta))
                return sorted(todos, key=lambda c: c.id)

            self._bm25_cache = await self._run(traer)
        filtros = filters or SearchFilters()
        return [c for c in self._bm25_cache if filtros.matches(c.metadata)]

    async def count(self) -> int:
        stats = await self._run(lambda: self._idx().describe_index_stats())
        return int((stats["namespaces"].get(self.namespace) or {"vector_count": 0})["vector_count"])

    async def reset(self) -> None:
        ids = await self.list_ids()
        for inicio in range(0, len(ids), 1000):
            await self.delete(ids[inicio : inicio + 1000])

    async def healthcheck(self) -> tuple[bool, str]:
        try:
            return True, f"índice '{self.index_name}'/{self.namespace}: {await self.count()} vectores"
        except Exception as exc:
            return False, f"{type(exc).__name__}: {exc}"


def create_vector_store(settings: Settings) -> VectorStore:
    if settings.vector_store == "pinecone":
        return PineconeVectorStore(settings)
    return ChromaVectorStore(settings.chroma_dir, settings.chroma_collection)
