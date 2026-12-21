"""Runtime: crea UNA vez por proceso todo lo que comparten la API y los workers.

Redis, job store, event bus, checkpointer, RAG (vector store + registro + recuperador),
perfil de la empresa, CRM y el grafo compilado. Las piezas se pueden inyectar (los
tests pasan fakeredis, LLMs simulados y un corpus en memoria) y lo que se abre acá
se cierra acá (AsyncExitStack), en orden inverso.

Arranque tolerante: si faltan las API keys o el índice, el proceso arranca igual,
/health lo informa y cada run falla con un error claro (no se cae la API).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage
from redis.asyncio import Redis

from backend.agents.checkpointer import open_checkpointer
from backend.agents.graph import GraphDeps, build_graph, run_config
from backend.agents.hitl import ASSISTANT_NAME
from backend.core.config import Settings
from backend.core.errors import AppError, ConfigError, StorageError, VectorStoreError
from backend.core.llm import LLMBundle
from backend.core.observability import ObservabilityState
from backend.domain.company import PerfilEmpresa, load_company_profile
from backend.domain.runs import FaultKind
from backend.rag.models import PliegoMetadata, RetrievedChunk, SearchFilters
from backend.rag.registry import DocumentRegistry
from backend.rag.vector_store import VectorStore
from backend.services.event_bus import EventBus
from backend.services.job_store import JobStore, RateLimiter
from backend.services.redis_client import create_redis
from backend.tools.crm_tools import CrmOutbox
from backend.tools.search_tools import Buscador, SearchToolkit

logger = logging.getLogger(__name__)

# Falla inyectada para el run en curso. La fija el worker (ContextVar: cada run corre en
# su propia tarea asyncio, así un run con falla no afecta a otro que corre en paralelo).
fault_var: ContextVar[FaultKind | None] = ContextVar("fault", default=None)


class GuardedSearch:
    """Envuelve el recuperador: abre el vector store la primera vez que se usa (la ingesta
    puede correr DESPUÉS de levantar la API) y aplica la falla inyectada, si la hay."""

    def __init__(self, buscador: Buscador, store: VectorStore | None, settings: Settings) -> None:
        self.buscador = buscador
        self.store = store
        self.settings = settings
        self._listo = store is None
        self._lock = asyncio.Lock()

    async def search(
        self, query: str, *, k: int | None = None, filters: SearchFilters | None = None, mode: Any = None
    ) -> list[RetrievedChunk]:
        if fault_var.get() == "vector_store":
            raise VectorStoreError("Vector store no disponible (falla inyectada con X-Fault-Injection).")
        await self.abrir()
        return await self.buscador.search(query, k=k, filters=filters, mode=mode)

    async def abrir(self) -> None:
        """Abre el vector store una sola vez (lo usan la búsqueda y /health). Si la colección
        todavía no existe, lanza y se reintenta en la próxima llamada."""
        if self._listo or self.store is None:
            return
        async with self._lock:
            if not self._listo:
                await self.store.ensure(
                    embedding_model=self.settings.embedding_model,
                    dimension=self.settings.embedding_dimension,
                    create=False,
                )
                self._listo = True


@dataclass
class Runtime:
    settings: Settings
    redis: Redis
    store: JobStore
    bus: EventBus
    rate_limiter: RateLimiter
    graph: Any  # CompiledStateGraph (la API no lo toca: lo usan los servicios y el worker)
    checkpointer: Any
    registry: DocumentRegistry | None = None
    vector_store: VectorStore | None = None
    crm: CrmOutbox | None = None
    # Si los LLM no se pudieron crear (falta la key), cada run falla con este error.
    llm_error: AppError | None = None
    observability: ObservabilityState | None = None
    # El mismo guard que usan las búsquedas: /health abre el vector store a través de él.
    # Sin esto, en un proceso que todavía no buscó nada (la API, si los runs los ejecuta el
    # worker) el store nunca se abría y /health lo marcaba "down" aunque funcionara.
    search_guard: GuardedSearch | None = None
    # metadata.csv de los pliegos: el título, la apertura y el número GDE que muestra el frontend.
    pliegos: dict[str, PliegoMetadata] = field(default_factory=dict)
    started_workers: int = 0
    extra: dict[str, Any] = field(default_factory=dict)

    async def history(self, thread_id: str) -> list[tuple[str, str]]:
        """(rol, texto) del chat, leído del CHECKPOINT: sobrevive a reinicios del servidor.

        Solo los mensajes del usuario y las respuestas finales ("assistant"): las notas
        internas de cada agente ([research] ..., [supervisor] ...) no son parte del chat.
        """
        snapshot = await self.graph.aget_state(run_config(thread_id, self.settings))
        salida: list[tuple[str, str]] = []
        for m in (snapshot.values or {}).get("messages", []):
            if isinstance(m, HumanMessage):
                salida.append(("user", m.text))
            elif isinstance(m, AIMessage) and m.name == ASSISTANT_NAME:
                salida.append(("assistant", m.text))
        return salida


def _crear_llms(settings: Settings) -> tuple[LLMBundle, AppError | None]:
    try:
        return LLMBundle.from_settings(settings), None
    except AppError as exc:
        logger.warning("No se pudieron crear los LLM (%s): los runs van a fallar hasta corregirlo.", exc.message)
        return LLMBundle.empty(), exc


async def _cargar_perfil(settings: Settings) -> PerfilEmpresa | ConfigError:
    try:
        return await asyncio.to_thread(load_company_profile, settings.company_profile_path)
    except Exception as exc:
        logger.warning("No se pudo cargar el perfil de la empresa (%s)", type(exc).__name__)
        return ConfigError(f"No se pudo cargar el perfil de la empresa ({settings.company_profile_path.name}).")


async def _cargar_pliegos(settings: Settings) -> dict[str, PliegoMetadata]:
    from backend.rag.loaders import load_pliegos_metadata

    try:
        return await load_pliegos_metadata(settings.pliegos_metadata_path)
    except Exception as exc:
        logger.warning("No se pudo leer metadata.csv (%s): se sigue sin metadatos de COMPR.AR.", exc)
        return {}


async def _crear_rag(settings: Settings) -> tuple[Buscador, DocumentRegistry, VectorStore]:
    from backend.rag.embeddings import create_embedder
    from backend.rag.hybrid_retriever import HybridRetriever
    from backend.rag.reranker import create_reranker
    from backend.rag.vector_store import create_vector_store

    store = create_vector_store(settings)
    reranker = create_reranker(settings) if settings.retrieval_mode == "hybrid_rerank" else None
    retriever = HybridRetriever(store, create_embedder(settings), settings, reranker)
    return retriever, DocumentRegistry(settings.registry_dir), store


@asynccontextmanager
async def open_runtime(
    settings: Settings,
    *,
    redis: Redis | None = None,
    llms: LLMBundle | None = None,
    buscador: Buscador | None = None,
    registry: Any = None,
    vector_store: VectorStore | None = None,
    perfil: PerfilEmpresa | None = None,
    pliegos: dict[str, PliegoMetadata] | None = None,
    hoy: Any = date.today,
) -> AsyncIterator[Runtime]:
    """Abre todas las dependencias y las cierra al salir. Lo inyectado no se cierra acá."""
    async with AsyncExitStack() as pila:
        if redis is None:
            redis = create_redis(settings)
            pila.push_async_callback(redis.aclose)
            try:
                await redis.ping()
            except Exception as exc:
                raise StorageError(
                    f"No se pudo conectar a Redis en REDIS_URL ({type(exc).__name__}). "
                    "¿Está levantado? Ver README: docker compose up -d redis"
                ) from exc
        checkpointer = await pila.enter_async_context(open_checkpointer(settings))

        if buscador is None:
            buscador, registry, vector_store = await _crear_rag(settings)
        guardado = GuardedSearch(buscador, vector_store, settings)
        search = SearchToolkit(guardado, registry, top_k=settings.retrieval_top_k) if registry is not None else None

        llm_error: AppError | None = None
        if llms is None:
            llms, llm_error = _crear_llms(settings)
        perfil_o_error = perfil if perfil is not None else await _cargar_perfil(settings)

        def obtener_perfil() -> PerfilEmpresa:
            if isinstance(perfil_o_error, ConfigError):
                raise perfil_o_error
            return perfil_o_error

        crm = CrmOutbox(redis, settings.crm_outbox_key, idempotencia_ttl_s=settings.run_ttl_seconds)
        metadatos = dict(pliegos) if pliegos is not None else await _cargar_pliegos(settings)
        deps = GraphDeps(
            settings=settings,
            llms=llms,
            search=search,
            perfil=obtener_perfil,
            pliegos=metadatos,
            crm=crm,
            hoy=hoy,
        )
        yield Runtime(
            settings=settings,
            redis=redis,
            store=JobStore(redis, ttl_seconds=settings.run_ttl_seconds, block_timeout_s=settings.redis_block_timeout_s),
            bus=EventBus(
                redis,
                maxlen=settings.event_stream_maxlen,
                ttl_seconds=settings.run_ttl_seconds,
                block_timeout_s=settings.redis_block_timeout_s,
            ),
            rate_limiter=RateLimiter(redis, limit=settings.rate_limit_runs_per_minute),
            graph=build_graph(checkpointer, deps),
            checkpointer=checkpointer,
            registry=registry,
            vector_store=vector_store,
            crm=crm,
            llm_error=llm_error,
            search_guard=guardado,
            pliegos=metadatos,
        )
