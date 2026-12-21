"""Configuración central del sistema (pydantic-settings).

Todo valor ajustable vive acá y se lee del `.env` o del entorno. Ver ADR 0007:
- Los campos son tipados y se validan al arrancar: una configuración inválida
  tumba el proceso con un mensaje claro, no un request en producción.
- Las API keys son `SecretStr`: se enmascaran en repr/logs/trazas y SOLO las
  fábricas (core/llm.py, rag/embeddings) las desenvuelven para pasarlas al SDK.
- Que falte una key NO es un error de configuración: se exige al crear el
  cliente. Así los tests y la ingesta en --dry-run funcionan sin keys.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, PositiveFloat, PositiveInt, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

# backend/core/config.py -> raíz del proyecto (licitaciones-intelligence/).
PROJECT_ROOT = Path(__file__).resolve().parents[2]

LLMProvider = Literal["anthropic", "openai"]
LLMRole = Literal["supervisor", "synthesizer", "specialist", "judge"]
Effort = Literal["low", "medium", "high", "xhigh", "max"]
VectorStoreKind = Literal["chroma", "pinecone"]
RetrievalMode = Literal["bm25", "vector", "hybrid", "hybrid_rerank"]
CheckpointerKind = Literal["redis", "sqlite", "memory"]
ObservabilityBackend = Literal["phoenix", "langsmith", "none"]


class Settings(BaseSettings):
    """Configuración completa, agrupada por sección (mismo orden que `.env.example`)."""

    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",  # el .env también trae variables de Docker/Vite que no son nuestras
        case_sensitive=False,
        validate_default=True,
        # "VAR=" en el .env equivale a no definirla (se usa el default), en lugar de un string vacío.
        env_ignore_empty=True,
    )

    # --- Aplicación -------------------------------------------------------
    app_name: str = "licitaciones-intelligence"
    environment: Literal["dev", "test", "prod"] = "dev"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    # JSON en contenedores (lo indexa cualquier colector); texto legible en la terminal de desarrollo.
    log_json: bool = True

    # --- LLM ----------------------------------------------------------------
    llm_provider: LLMProvider = "anthropic"
    # Sonnet razona y redacta (supervisor, sintetizador); Haiku hace las tareas acotadas
    # (especialistas, juez). IDs verificados en la documentación de Anthropic (2026-12).
    supervisor_model: str = "claude-sonnet-5-5"
    synthesizer_model: str = "claude-sonnet-5-5"
    specialist_model: str = "claude-haiku-5-5"
    judge_model: str = "claude-haiku-5-5"
    # Alternativa opcional (LLM_PROVIDER=openai): import diferido, el proyecto no depende de OpenAI.
    openai_supervisor_model: str = "gpt-4.1"
    openai_specialist_model: str = "gpt-4.1-mini"
    llm_max_tokens: PositiveInt = 8192
    llm_max_retries: int = Field(default=2, ge=0, le=10)
    llm_timeout_s: PositiveFloat = 120.0
    # Esfuerzo de razonamiento (output_config.effort). None = el default del modelo.
    # Sin `temperature`: los modelos actuales de Anthropic la rechazan con un 400.
    supervisor_effort: Effort | None = None
    specialist_effort: Effort | None = None
    # Fallback del lado del servidor ante una negativa por política (stop_reason="refusal"):
    # el servidor reintenta con el modelo sustituto por defecto. En los modelos sin
    # fallback el request corre igual, solo con el modelo pedido.
    anthropic_refusal_fallback: bool = True

    # --- API keys (solo desde el .env; nunca en código, logs ni frontend) ---
    anthropic_api_key: SecretStr | None = None
    openai_api_key: SecretStr | None = None
    voyage_api_key: SecretStr | None = None
    pinecone_api_key: SecretStr | None = None
    # Protege POST /runs/{id}/approval (header X-Approval-Key).
    approval_api_key: SecretStr | None = None

    # --- Embeddings y reranking (SIEMPRE Voyage AI) -------------------------
    # voyage-4: 4.ª generación, multilingüe, 32k de contexto, 1024 dimensiones por defecto.
    embedding_model: str = "voyage-4"
    embedding_dimension: PositiveInt = 1024
    embedding_batch_size: PositiveInt = 64
    # rerank-3: modelo recomendado por Voyage (docs.voyageai.com/docs/reranker, verificado 2026-12-19),
    # 32k tokens de contexto. rerank-3-lite es la alternativa más rápida y barata.
    rerank_model: str = "rerank-3"
    # Cuántos candidatos del híbrido recibe el reranker. Tienen que ser MÁS que top_k: si
    # recibe solo 5, puede reordenarlos pero no rescatar la página correcta del puesto 12.
    rerank_candidates: PositiveInt = 20

    # --- RAG ----------------------------------------------------------------
    chunk_size_tokens: PositiveInt = 600
    chunk_overlap_tokens: int = Field(default=80, ge=0)
    tiktoken_encoding: str = "cl100k_base"
    retrieval_top_k: PositiveInt = 5
    # Candidatos que trae cada recuperador antes de fusionar (y de rerankear).
    retrieval_fetch_k: PositiveInt = 20
    hybrid_weight_bm25: float = Field(default=0.5, ge=0.0, le=1.0)
    # Modo por defecto de las búsquedas de los agentes; se eligió con scripts/evaluate_rag.py (ADR 0008).
    retrieval_mode: RetrievalMode = "vector"
    # Por debajo de este promedio de caracteres por página, el PDF se considera escaneado.
    min_chars_per_page: PositiveInt = 40

    # --- Vector store -----------------------------------------------------------
    vector_store: VectorStoreKind = "chroma"
    chroma_dir: Path = PROJECT_ROOT / "vector_store" / "chroma"
    chroma_collection: str = "licitaciones"
    # Registro de documentos y texto limpio por página (visor de citas y leer_pagina).
    registry_dir: Path = PROJECT_ROOT / "vector_store" / "registry"
    pinecone_index: str | None = None
    pinecone_namespace: str = "licitaciones"

    # --- Datos --------------------------------------------------------------
    data_dir: Path = PROJECT_ROOT / "data"
    company_profile_path: Path = PROJECT_ROOT / "data" / "company" / "perfil_empresa.json"
    golden_set_path: Path = PROJECT_ROOT / "data" / "eval" / "golden_set.json"
    # Rangos de páginas a indexar de cada PDF normativo. Vacío = <data_dir>/raw/normativa/secciones.csv.
    normativa_sections_path: Path | None = None

    # --- Agentes: guardrails deterministas ----------------------------------
    max_steps: PositiveInt = 14
    max_revisions: int = Field(default=2, ge=0)
    recursion_limit: PositiveInt = 60
    max_agent_steps: PositiveInt = 6
    min_judge_score: int = Field(default=3, ge=1, le=5)
    min_grounding_score: int = Field(default=4, ge=1, le=5)

    # --- HITL ---------------------------------------------------------------
    # Si el costo estimado de un run supera este umbral, se pide aprobación antes de ejecutarlo.
    hitl_cost_threshold_usd: PositiveFloat = 0.05
    # Lista de Redis que simula el CRM (patrón outbox: otro proceso la consumiría).
    crm_outbox_key: str = Field(default="crm:oportunidades", min_length=3)

    # --- Redis, runs y worker ------------------------------------------------
    redis_url: str = "redis://localhost:6379/0"
    # redis-py usa socket_timeout=5 por defecto: toda lectura bloqueante (BLPOP, XREAD BLOCK)
    # debe bloquear MENOS que eso y reintentar en un bucle. Si no: "Timeout reading from ...".
    redis_socket_timeout_s: PositiveFloat = 5.0
    redis_block_timeout_s: PositiveFloat = 2.0
    run_ttl_seconds: PositiveInt = 7 * 24 * 3600
    event_stream_maxlen: PositiveInt = 5000
    checkpointer: CheckpointerKind = "redis"
    sqlite_checkpoint_path: Path = PROJECT_ROOT / "vector_store" / "checkpoints.sqlite"
    # Workers asyncio dentro del proceso de la API. 0 = solo workers externos.
    worker_concurrency: int = Field(default=2, ge=0, le=32)
    run_timeout_s: PositiveFloat = 300.0
    shutdown_grace_s: PositiveFloat = 10.0

    # --- API ------------------------------------------------------------------
    api_prefix: str = "/api/v1"
    # NoDecode: se acepta "http://a,http://b" en el .env en lugar de exigir JSON.
    cors_origins: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["http://localhost:5173", "http://localhost:8080"]
    )
    rate_limit_runs_per_minute: PositiveInt = 10
    sse_heartbeat_s: PositiveFloat = 15.0
    # Header X-Fault-Injection: vector_store => ese run ve el vector store caído. Solo para el
    # smoke test (demuestra FAILED + traza en ERROR); apagado por defecto y en producción.
    enable_fault_injection: bool = False

    # --- Observabilidad -------------------------------------------------------
    observability_backend: ObservabilityBackend = "phoenix"
    phoenix_collector_endpoint: str = "http://localhost:6006"
    phoenix_project_name: str = "licitaciones-intelligence"
    # El instrumentor del SDK de Anthropic duplica tokens y costo junto al de LangChain (M7).
    phoenix_instrument_anthropic_sdk: bool = False

    # --- Costos (USD por millón de tokens: entrada, salida) ------------------
    # Precios de lista de Anthropic, 2026-12. Se usan para estimar el costo y el umbral del HITL.
    model_prices_usd_per_mtok: dict[str, tuple[float, float]] = Field(
        default_factory=lambda: {
            "claude-sonnet-5-5": (2.0, 10.0),
            "claude-haiku-5-5": (0.10, 0.50),
        }
    )

    # ------------------------------------------------------------------------
    @field_validator("cors_origins", mode="before")
    @classmethod
    def _split_csv(cls, value: object) -> object:
        if isinstance(value, str):
            return [origen.strip() for origen in value.split(",") if origen.strip()]
        return value

    @field_validator(
        "chroma_dir", "registry_dir", "data_dir", "company_profile_path", "golden_set_path", "sqlite_checkpoint_path"
    )
    @classmethod
    def _resolve_path(cls, value: Path) -> Path:
        # Rutas relativas del .env (./vector_store/...) se resuelven desde la raíz del proyecto,
        # no desde el directorio actual: así la API, el worker y los scripts ven lo mismo.
        return value if value.is_absolute() else (PROJECT_ROOT / value).resolve()

    @field_validator("normativa_sections_path")
    @classmethod
    def _resolve_optional_path(cls, value: Path | None) -> Path | None:
        return None if value is None else cls._resolve_path(value)

    @field_validator("api_prefix")
    @classmethod
    def _normalize_prefix(cls, value: str) -> str:
        return "/" + value.strip("/") if value.strip("/") else ""

    @model_validator(mode="after")
    def _coherence(self) -> Settings:
        """Reglas entre campos: fallar al arrancar, no en mitad de un run."""
        if self.chunk_overlap_tokens >= self.chunk_size_tokens:
            raise ValueError("CHUNK_OVERLAP_TOKENS debe ser menor que CHUNK_SIZE_TOKENS.")
        if self.redis_block_timeout_s >= self.redis_socket_timeout_s:
            raise ValueError(
                "REDIS_BLOCK_TIMEOUT_S debe ser menor que REDIS_SOCKET_TIMEOUT_S: si una lectura "
                "bloqueante supera el socket_timeout, redis-py corta con 'Timeout reading from ...'."
            )
        if self.min_grounding_score < self.min_judge_score:
            raise ValueError("MIN_GROUNDING_SCORE no puede ser menor que MIN_JUDGE_SCORE.")
        if self.rerank_candidates < self.retrieval_top_k:
            raise ValueError("RERANK_CANDIDATES debe ser >= RETRIEVAL_TOP_K.")
        if self.retrieval_fetch_k < self.retrieval_top_k:
            raise ValueError("RETRIEVAL_FETCH_K debe ser mayor o igual que RETRIEVAL_TOP_K.")
        if self.vector_store == "pinecone" and not self.pinecone_index:
            raise ValueError("VECTOR_STORE=pinecone requiere PINECONE_INDEX.")
        return self

    # --- Derivados ------------------------------------------------------------
    @property
    def pliegos_dir(self) -> Path:
        return self.data_dir / "raw" / "pliegos"

    @property
    def normativa_dir(self) -> Path:
        return self.data_dir / "raw" / "normativa"

    @property
    def pliegos_metadata_path(self) -> Path:
        return self.pliegos_dir / "metadata.csv"

    @property
    def sections_path(self) -> Path:
        return self.normativa_sections_path or self.normativa_dir / "secciones.csv"

    @property
    def hybrid_weights(self) -> tuple[float, float]:
        """Pesos (bm25, vector) del EnsembleRetriever; siempre suman 1."""
        return (self.hybrid_weight_bm25, round(1.0 - self.hybrid_weight_bm25, 6))

    def model_for(self, role: LLMRole) -> str:
        """Modelo configurado para un rol, según el proveedor activo."""
        if self.llm_provider == "openai":
            es_principal = role in ("supervisor", "synthesizer")
            return self.openai_supervisor_model if es_principal else self.openai_specialist_model
        return {
            "supervisor": self.supervisor_model,
            "synthesizer": self.synthesizer_model,
            "specialist": self.specialist_model,
            "judge": self.judge_model,
        }[role]

    def effort_for(self, role: LLMRole) -> Effort | None:
        return self.supervisor_effort if role in ("supervisor", "synthesizer") else self.specialist_effort


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Settings del proceso (cacheados). En los tests se construye `Settings(...)` directamente."""
    return Settings()
