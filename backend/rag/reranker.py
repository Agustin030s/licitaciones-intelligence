"""Reranking con Voyage (modo `hybrid_rerank`, modelo `RERANK_MODEL`, `rerank-3` por defecto).

El híbrido (BM25 + vectorial con RRF) entrega `RERANK_CANDIDATES` candidatos (20) y el
reranker devuelve los `top_k` (5) mejores. El reranker es un cross-encoder: lee la
pregunta y cada candidato JUNTOS, así que no depende de las posiciones que fusionó el
RRF. Agrega latencia y costo: se mide contra los otros modos con scripts/evaluate_rag.py.

Si el reranker falla, se degrada al orden del híbrido con un warning: es una mejora
de calidad, no una dependencia crítica (a diferencia del vector store).
"""

from __future__ import annotations

import logging
import os
from typing import Any, Protocol

from backend.core.config import Settings
from backend.core.errors import ConfigError
from backend.core.retry import with_retries
from backend.rag.models import RetrievedChunk

logger = logging.getLogger(__name__)


class Reranker(Protocol):
    async def rerank(self, query: str, candidatos: list[RetrievedChunk], top_k: int) -> list[RetrievedChunk]: ...


class NoopReranker:
    """Sin reranking: respeta el orden del híbrido."""

    async def rerank(self, query: str, candidatos: list[RetrievedChunk], top_k: int) -> list[RetrievedChunk]:
        return candidatos[:top_k]


class VoyageReranker:
    def __init__(self, settings: Settings, client: Any | None = None) -> None:
        self.model = settings.rerank_model
        if client is not None:  # inyección para los tests
            self._client = client
            return
        if settings.voyage_api_key is None:
            raise ConfigError("El reranker (RETRIEVAL_MODE=hybrid_rerank) requiere VOYAGE_API_KEY.")
        os.environ.setdefault("HF_HUB_VERBOSITY", "error")
        import voyageai

        self._client = voyageai.AsyncClient(api_key=settings.voyage_api_key.get_secret_value(), max_retries=0)

    async def rerank(self, query: str, candidatos: list[RetrievedChunk], top_k: int) -> list[RetrievedChunk]:
        if not candidatos:
            return []

        async def llamada() -> Any:
            return await self._client.rerank(
                query, [c.text for c in candidatos], model=self.model, top_k=min(top_k, len(candidatos))
            )

        try:
            resultado = await with_retries(llamada, descripcion="Voyage rerank", intentos=2)
        except Exception as exc:
            logger.warning("Rerank falló (%s): se usa el orden del híbrido.", type(exc).__name__)
            return candidatos[:top_k]
        return [
            candidatos[r.index].model_copy(update={"score": float(r.relevance_score), "reranked": True})
            for r in resultado.results
        ]


def create_reranker(settings: Settings) -> Reranker:
    """Voyage solo si el modo por defecto lo usa: así los otros modos no exigen la key del reranker."""
    return VoyageReranker(settings) if settings.retrieval_mode == "hybrid_rerank" else NoopReranker()
