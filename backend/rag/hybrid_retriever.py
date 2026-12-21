"""Recuperador híbrido: BM25 (español) + vectorial (Voyage), fusionados con RRF, más reranking opcional.

Por qué híbrido en este dominio:
- Las preguntas sobre licitaciones nombran cosas EXACTAS: "Art. 78", "5 %",
  "LPU 12/2026", "garantía de impugnación". BM25 las encuentra literalmente; los
  embeddings a veces las diluyen.
- Las preguntas también parafrasean ("¿cuánto tengo para quejarme del dictamen?").
  Ahí gana el vectorial.
- RRF combina RANGOS, no puntajes: no hace falta calibrar escalas que no son comparables.

La fusión usa `EnsembleRetriever.weighted_reciprocal_rank` (langchain-classic) sobre las
listas que obtenemos nosotros en paralelo (`asyncio.gather`). Así reutilizamos el RRF
estándar y además sabemos qué recuperador aportó cada chunk (dato útil para depurar y
para la evaluación).

Filtros (`doc_type`, `doc_id`): se aplican ANTES de rankear, en los dos recuperadores.
Filtrar después del top-k perdería resultados relevantes.
"""

from __future__ import annotations

import asyncio
import logging
import re
import unicodedata
from collections import OrderedDict
from typing import Any, Literal

from langchain_classic.retrievers import EnsembleRetriever
from langchain_core.callbacks import AsyncCallbackManagerForRetrieverRun, CallbackManagerForRetrieverRun
from langchain_core.documents import Document
from langchain_core.retrievers import BaseRetriever
from pydantic import ConfigDict
from rank_bm25 import BM25Okapi

from backend.core.config import RetrievalMode, Settings
from backend.core.errors import ConfigError
from backend.rag.embeddings import Embedder
from backend.rag.models import RetrievedChunk, SearchFilters
from backend.rag.reranker import NoopReranker, Reranker
from backend.rag.vector_store import StoredChunk, VectorStore

logger = logging.getLogger(__name__)

SearchMode = RetrievalMode
RRF_C = 60  # constante estándar de RRF (Cormack et al., 2009)

# ---------------------------------------------------------------------------
# Tokenizador BM25 para español jurídico-administrativo
# ---------------------------------------------------------------------------
_STOPWORDS = frozenset(
    [
        "a",
        "al",
        "ante",
        "bajo",
        "con",
        "contra",
        "de",
        "del",
        "desde",
        "durante",
        "e",
        "el",
        "ella",
        "ellas",
        "ellos",
        "en",
        "entre",
        "es",
        "esa",
        "ese",
        "eso",
        "esta",
        "este",
        "esto",
        "fue",
        "ha",
        "han",
        "hasta",
        "la",
        "las",
        "le",
        "les",
        "lo",
        "los",
        "mas",
        "me",
        "mi",
        "muy",
        "ni",
        "no",
        "nos",
        "o",
        "os",
        "para",
        "pero",
        "por",
        "que",
        "se",
        "ser",
        "si",
        "sin",
        "sobre",
        "son",
        "su",
        "sus",
        "tal",
        "tambien",
        "te",
        "tiene",
        "tu",
        "un",
        "una",
        "uno",
        "unos",
        "unas",
        "y",
        "ya",
        "cual",
        "cuales",
        "como",
        "cuando",
        "donde",
        "cuanto",
        "cuanta",
    ]
)
_TOKEN_RE = re.compile(
    r"(?P<art>\b(?:art(?:iculo|\.)?|clausula|inc(?:iso|\.)?)\s*(?:n[°º.o]?\s*)?(?P<artnum>\d+[a-z]?)\b)"
    r"|(?P<pct>\d+(?:[.,]\d+)?\s?%)"
    r"|(?P<code>\b[a-z]{1,10}(?:[-/][a-z0-9]+)*[-/]\d[\w\-/]*)"  # LPU-12/2026, IF-2026-123-APN, ley-27275
    r"|(?P<num>\d+(?:[.,/]\d+)*)"
    r"|(?P<word>[a-zñ]+(?:[a-zñ0-9_]*))"
)


def _sin_tildes(texto: str) -> str:
    # Se conserva la ñ: "año" y "ano" no son lo mismo.
    texto = texto.replace("ñ", "\0").replace("Ñ", "\0")
    plano = unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode()
    return plano.replace("\0", "ñ")


def _normalizar_numero(num: str) -> str:
    """1.234.567,89 -> 1234567,89 ; 30 -> 30 ; 1030/2016 queda igual."""
    if "/" in num:
        return num
    if re.fullmatch(r"\d{1,3}(?:\.\d{3})+(?:,\d+)?", num):
        return num.replace(".", "")
    return num


def tokenize_es(texto: str) -> list[str]:
    """Tokeniza para BM25 conservando lo que importa en una licitación.

    - "Art. 78", "artículo 78" y "ART 78" producen el mismo token `art_78` (y además `78`).
    - "5%" y "5 %" producen `5%` (y `5`).
    - Códigos como "LPU-12/2026" quedan enteros (y además sus partes numéricas); igual
      "1030/16" -> `1030/16`, `1030`, `16`.
    - Montos "1.234.567,89" se normalizan a "1234567,89".
    - Minúsculas, sin tildes (salvo la ñ) y sin stopwords.
    """
    tokens: list[str] = []
    for m in _TOKEN_RE.finditer(_sin_tildes(texto.lower())):
        if m.group("art"):
            num = m.group("artnum")
            tokens += [f"art_{num}", num]
        elif m.group("pct"):
            valor = m.group("pct").replace(" ", "").replace("%", "").replace(".", ",")
            tokens += [f"{valor}%", valor]
        elif m.group("code"):
            codigo = m.group("code")
            tokens.append(codigo)
            tokens += [p for p in re.split(r"[-/]", codigo) if p.isdigit()]
        elif m.group("num"):
            numero = _normalizar_numero(m.group("num"))
            tokens.append(numero)
            if "/" in numero:
                # "Decreto 1030/16" y "Decreto 1030/2016" son la misma norma: el número
                # suelto (1030) es lo que las une.
                tokens += numero.split("/")
        else:
            palabra = m.group("word")
            if palabra not in _STOPWORDS and len(palabra) > 1:
                tokens.append(palabra)
    return tokens


# ---------------------------------------------------------------------------
# Índice BM25 con filtros
# ---------------------------------------------------------------------------
class BM25Index:
    """BM25Okapi sobre el corpus del vector store, con un sub-índice por combinación de filtros.

    Construir BM25 sobre el subconjunto filtrado (y no filtrar después) mantiene
    correctos los IDF y no pierde resultados. Los sub-índices se cachean (LRU).
    """

    def __init__(self, chunks: list[StoredChunk], *, max_cached: int = 32) -> None:
        self._chunks = chunks
        self._tokens = [tokenize_es(c.text) for c in chunks]
        self._cache: OrderedDict[tuple[str | None, str | None, str | None], tuple[BM25Okapi | None, list[int]]] = (
            OrderedDict()
        )
        self._max_cached = max_cached

    def __len__(self) -> int:
        return len(self._chunks)

    def _sub_index(self, filters: SearchFilters) -> tuple[BM25Okapi | None, list[int]]:
        clave = filters.cache_key
        if clave in self._cache:
            self._cache.move_to_end(clave)
            return self._cache[clave]
        posiciones = [i for i, c in enumerate(self._chunks) if filters.matches(c.metadata)]
        corpus = [self._tokens[i] for i in posiciones]
        indice = BM25Okapi(corpus) if corpus and any(corpus) else None
        self._cache[clave] = (indice, posiciones)
        if len(self._cache) > self._max_cached:
            self._cache.popitem(last=False)
        return indice, posiciones

    def search(self, query: str, k: int, filters: SearchFilters | None = None) -> list[StoredChunk]:
        """Top-k por BM25 (solo resultados con puntaje > 0: un 0 es "no comparte ningún término")."""
        indice, posiciones = self._sub_index(filters or SearchFilters())
        consulta = tokenize_es(query)
        if indice is None or not consulta:
            return []
        puntajes = indice.get_scores(consulta)
        orden = sorted(range(len(posiciones)), key=lambda j: puntajes[j], reverse=True)[:k]
        return [
            StoredChunk(
                self._chunks[posiciones[j]].id,
                self._chunks[posiciones[j]].text,
                self._chunks[posiciones[j]].metadata,
                float(puntajes[j]),
            )
            for j in orden
            if puntajes[j] > 0
        ]


# ---------------------------------------------------------------------------
# Recuperadores LangChain (async nativos)
# ---------------------------------------------------------------------------
def _a_document(c: StoredChunk, origen: str) -> Document:
    return Document(
        id=c.id, page_content=c.text, metadata={**c.metadata, "chunk_id": c.id, "_score_" + origen: c.score}
    )


class _AsyncOnlyRetriever(BaseRetriever):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    def _get_relevant_documents(self, query: str, *, run_manager: CallbackManagerForRetrieverRun) -> list[Document]:
        raise NotImplementedError("Este recuperador es async: usá `ainvoke`.")


class BM25FilteredRetriever(_AsyncOnlyRetriever):
    index: Any
    k: int
    filters: SearchFilters | None = None

    async def _aget_relevant_documents(
        self, query: str, *, run_manager: AsyncCallbackManagerForRetrieverRun
    ) -> list[Document]:
        # BM25 es CPU-bound: fuera del event loop.
        resultados = await asyncio.to_thread(self.index.search, query, self.k, self.filters)
        return [_a_document(c, "bm25") for c in resultados]


class VectorRetriever(_AsyncOnlyRetriever):
    store: Any
    embedder: Any
    k: int
    filters: SearchFilters | None = None

    async def _aget_relevant_documents(
        self, query: str, *, run_manager: AsyncCallbackManagerForRetrieverRun
    ) -> list[Document]:
        vector = await self.embedder.embed_query(query)  # input_type="query"
        resultados = await self.store.query(vector, self.k, self.filters)
        return [_a_document(c, "vector") for c in resultados]


# ---------------------------------------------------------------------------
# Fachada
# ---------------------------------------------------------------------------
class HybridRetriever:
    """Punto de entrada del RAG para las herramientas de los agentes y la evaluación."""

    def __init__(
        self,
        store: VectorStore,
        embedder: Embedder,
        settings: Settings,
        reranker: Reranker | None = None,
    ) -> None:
        self.store = store
        self.embedder = embedder
        self.reranker = reranker or NoopReranker()
        self.top_k = settings.retrieval_top_k
        self.fetch_k = settings.retrieval_fetch_k
        self.rerank_candidates = settings.rerank_candidates
        self.default_mode: SearchMode = settings.retrieval_mode
        self.weights = list(settings.hybrid_weights)
        self._bm25: BM25Index | None = None
        self._lock = asyncio.Lock()

    async def bm25_index(self) -> BM25Index:
        """El índice BM25 se construye una vez desde el vector store (perezoso y protegido por un lock)."""
        if self._bm25 is None:
            async with self._lock:
                if self._bm25 is None:
                    chunks = await self.store.all_chunks()
                    self._bm25 = await asyncio.to_thread(BM25Index, chunks)
                    logger.info("Índice BM25 construido: %d chunks", len(chunks))
        return self._bm25

    def invalidate(self) -> None:
        """Llamar después de una ingesta para reconstruir el BM25 con el corpus nuevo."""
        self._bm25 = None

    async def search(
        self,
        query: str,
        *,
        k: int | None = None,
        filters: SearchFilters | None = None,
        mode: SearchMode | None = None,
    ) -> list[RetrievedChunk]:
        """Busca en el modo pedido (o en RETRIEVAL_MODE).

        - bm25 / vector: un solo recuperador.
        - hybrid: fusión RRF de los dos; devuelve el top-k de la fusión.
        - hybrid_rerank: la fusión entrega RERANK_CANDIDATES candidatos y el reranker
          elige los k mejores.
        """
        mode = mode or self.default_mode
        k = k or self.top_k
        fetch_k = max(self.fetch_k, k, self.rerank_candidates if mode == "hybrid_rerank" else 0)
        bm25 = BM25FilteredRetriever(index=await self.bm25_index(), k=fetch_k, filters=filters)
        vectorial = VectorRetriever(store=self.store, embedder=self.embedder, k=fetch_k, filters=filters)

        if mode == "bm25":
            return self._a_resultados(await bm25.ainvoke(query), {"bm25"})[:k]
        if mode == "vector":
            return self._a_resultados(await vectorial.ainvoke(query), {"vector"})[:k]

        lista_bm25, lista_vector = await asyncio.gather(bm25.ainvoke(query), vectorial.ainvoke(query))
        ensemble = EnsembleRetriever(retrievers=[bm25, vectorial], weights=self.weights, c=RRF_C, id_key="chunk_id")
        fusionados = ensemble.weighted_reciprocal_rank([lista_bm25, lista_vector])

        rrf = self._rrf_scores([lista_bm25, lista_vector])
        en_bm25 = {d.metadata["chunk_id"] for d in lista_bm25}
        en_vector = {d.metadata["chunk_id"] for d in lista_vector}
        candidatos = [
            RetrievedChunk(
                chunk_id=d.metadata["chunk_id"],
                text=d.page_content,
                metadata=self._limpiar_meta(d.metadata),
                score=round(rrf[d.metadata["chunk_id"]], 6),
                retrievers=self._procedencia(d.metadata["chunk_id"], en_bm25, en_vector),
            )
            for d in fusionados
        ]
        if mode == "hybrid_rerank":
            if isinstance(self.reranker, NoopReranker):
                raise ConfigError("El modo hybrid_rerank necesita un reranker (VoyageReranker).")
            return await self.reranker.rerank(query, candidatos[: self.rerank_candidates], k)
        return candidatos[:k]

    def _rrf_scores(self, listas: list[list[Document]]) -> dict[str, float]:
        """Mismo cálculo que EnsembleRetriever (que no expone el puntaje): sum(w / (rank + c))."""
        puntajes: dict[str, float] = {}
        for lista, peso in zip(listas, self.weights, strict=True):
            for rango, doc in enumerate(lista, start=1):
                cid = doc.metadata["chunk_id"]
                puntajes[cid] = puntajes.get(cid, 0.0) + peso / (rango + RRF_C)
        return puntajes

    @staticmethod
    def _procedencia(cid: str, en_bm25: set[str], en_vector: set[str]) -> list[Literal["bm25", "vector"]]:
        origen: list[Literal["bm25", "vector"]] = []
        if cid in en_bm25:
            origen.append("bm25")
        if cid in en_vector:
            origen.append("vector")
        return origen

    @staticmethod
    def _limpiar_meta(meta: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in meta.items() if not k.startswith("_score_") and k != "chunk_id"}

    def _a_resultados(self, docs: list[Document], origen: set[str]) -> list[RetrievedChunk]:
        clave = "_score_" + next(iter(origen))
        return [
            RetrievedChunk(
                chunk_id=d.metadata["chunk_id"],
                text=d.page_content,
                metadata=self._limpiar_meta(d.metadata),
                score=float(d.metadata.get(clave, 0.0)),
                retrievers=sorted(origen),  # type: ignore[arg-type]
            )
            for d in docs
        ]
