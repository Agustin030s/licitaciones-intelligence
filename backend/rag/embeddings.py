"""Embeddings: SIEMPRE Voyage AI (política de proveedores). Nunca embeddings de OpenAI.

- `input_type="document"` al indexar y `input_type="query"` al consultar: Voyage
  codifica distinto cada rol y eso mejora el recall de forma medible.
- Cliente ASYNC del SDK (`voyageai.AsyncClient`): nada bloqueante dentro de async def.
- Reintentos propios con backoff (core/retry.py); el SDK queda con max_retries=0
  para no multiplicar los reintentos.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Protocol, runtime_checkable

from backend.core.config import Settings
from backend.core.errors import ConfigError, EmbeddingError
from backend.core.retry import with_retries

logger = logging.getLogger(__name__)


@runtime_checkable
class Embedder(Protocol):
    model: str
    dimension: int

    async def embed_documents(self, textos: list[str]) -> list[list[float]]: ...

    async def embed_query(self, texto: str) -> list[float]: ...


class VoyageEmbedder:
    """Embedder de Voyage AI con lotes, reintentos y conteo de tokens."""

    def __init__(self, settings: Settings) -> None:
        if settings.voyage_api_key is None or not settings.voyage_api_key.get_secret_value().strip():
            raise ConfigError("Falta VOYAGE_API_KEY en el .env (los embeddings son siempre de Voyage AI).")
        # voyageai consulta Hugging Face para su tokenizer: se silencia el aviso "unauthenticated
        # requests". Tiene que fijarse ANTES del import (lección del M6).
        os.environ.setdefault("HF_HUB_VERBOSITY", "error")
        import voyageai

        self.model = settings.embedding_model
        self.dimension = settings.embedding_dimension
        self.batch_size = settings.embedding_batch_size
        self.total_tokens = 0
        self._client: Any = voyageai.AsyncClient(
            api_key=settings.voyage_api_key.get_secret_value(), max_retries=0, timeout=60
        )

    async def _embed(self, textos: list[str], input_type: str) -> list[list[float]]:
        async def llamada() -> Any:
            return await self._client.embed(
                textos, model=self.model, input_type=input_type, output_dimension=self.dimension
            )

        try:
            resultado = await with_retries(llamada, descripcion=f"Voyage embed ({len(textos)} textos)")
        except Exception as exc:
            raise EmbeddingError(f"Voyage AI no pudo generar los embeddings ({type(exc).__name__}).") from exc
        self.total_tokens += int(getattr(resultado, "total_tokens", 0))
        return [list(map(float, v)) for v in resultado.embeddings]

    async def embed_documents(self, textos: list[str]) -> list[list[float]]:
        vectores: list[list[float]] = []
        for inicio in range(0, len(textos), self.batch_size):
            lote = textos[inicio : inicio + self.batch_size]
            vectores.extend(await self._embed(lote, "document"))
            logger.info("Embeddings: %d/%d", min(inicio + self.batch_size, len(textos)), len(textos))
        return vectores

    async def embed_query(self, texto: str) -> list[float]:
        return (await self._embed([texto], "query"))[0]


def create_embedder(settings: Settings) -> Embedder:
    return VoyageEmbedder(settings)
