"""Fábrica de LLMs: Anthropic (Claude) como proveedor principal, OpenAI como alternativa opcional.

Reglas de la política de proveedores (ver README, "Política de proveedores"):
- Cada ROL recibe su modelo desde la configuración. Ningún módulo escribe un ID de modelo.
- Nunca se pasa `temperature`: los modelos actuales de Anthropic la rechazan (400).
- La salida estructurada con Claude usa `method="json_schema"` (salida estructurada
  nativa). El método por defecto fuerza una herramienta (`tool_choice`), y los
  modelos actuales lo rechazan.
- La key se pasa EXPLÍCITA desde Settings (SecretStr). Ningún otro módulo la lee.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal, cast

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.runnables import Runnable

from backend.core.config import LLMRole, Settings, get_settings
from backend.core.errors import ConfigError, LLMError

logger = logging.getLogger(__name__)

# Beta del fallback del lado del servidor ante una negativa por política (refusal).
REFUSAL_FALLBACK_BETA = "server-side-fallback-2026-07-01"


def _require_key(settings: Settings, campo: Literal["anthropic_api_key", "openai_api_key"]) -> str:
    secreto = getattr(settings, campo)
    if secreto is None or not secreto.get_secret_value().strip():
        raise ConfigError(f"Falta {campo.upper()} en el .env (copiá .env.example a .env y completala).")
    return str(secreto.get_secret_value())


def _anthropic(role: LLMRole, settings: Settings) -> BaseChatModel:
    from langchain_anthropic import ChatAnthropic

    kwargs: dict[str, Any] = {
        "model": settings.model_for(role),
        "max_tokens": settings.llm_max_tokens,  # obligatorio en la API de Anthropic
        "max_retries": settings.llm_max_retries,
        "timeout": settings.llm_timeout_s,
        "api_key": _require_key(settings, "anthropic_api_key"),
    }
    if effort := settings.effort_for(role):
        kwargs["effort"] = effort
    if settings.anthropic_refusal_fallback:
        # "default": el servidor elige el sustituto según la categoría de la negativa.
        # En un modelo sin fallback (p. ej. Haiku) el request corre solo con el modelo pedido.
        kwargs["betas"] = [REFUSAL_FALLBACK_BETA]
        kwargs["model_kwargs"] = {"fallbacks": "default"}
    return ChatAnthropic(**kwargs)


def _openai(role: LLMRole, settings: Settings) -> BaseChatModel:
    # Import diferido: langchain-openai NO está en requirements.txt. El proyecto nunca depende de él.
    try:
        from langchain_openai import ChatOpenAI
    except ImportError as exc:
        raise ConfigError("LLM_PROVIDER=openai requiere instalar: pip install langchain-openai") from exc
    kwargs: dict[str, Any] = {
        "model": settings.model_for(role),
        "max_tokens": settings.llm_max_tokens,
        "max_retries": settings.llm_max_retries,
        "timeout": settings.llm_timeout_s,
        "api_key": _require_key(settings, "openai_api_key"),
    }
    return cast(BaseChatModel, ChatOpenAI(**kwargs))


# Registro proveedor -> constructor: sumar un proveedor es sumar una línea.
PROVIDERS: dict[str, Callable[[LLMRole, Settings], BaseChatModel]] = {
    "anthropic": _anthropic,
    "openai": _openai,
}


def create_chat_model(role: LLMRole, settings: Settings | None = None) -> BaseChatModel:
    """Crea el chat model de un rol: supervisor/synthesizer (Sonnet) o specialist/judge (Haiku)."""
    settings = settings or get_settings()
    constructor = PROVIDERS.get(settings.llm_provider)
    if constructor is None:  # pragma: no cover - Literal en Settings ya lo impide
        raise ConfigError(f"LLM_PROVIDER desconocido: {settings.llm_provider}")
    logger.info("LLM para el rol %s: %s/%s", role, settings.llm_provider, settings.model_for(role))
    return constructor(role, settings)


def structured(llm: Any, schema: type, settings: Settings | None = None) -> Runnable[Any, Any]:
    """Devuelve un runnable cuya salida es una instancia de `schema` (Pydantic).

    Con Claude: `method="json_schema"`. Recordatorio aprendido en el M6: no usar
    `Field(ge=..., le=...)` en estos schemas (la salida estructurada no admite
    restricciones numéricas); acotar en un validador.
    """
    settings = settings or get_settings()
    if settings.llm_provider == "anthropic":
        return llm.with_structured_output(schema, method="json_schema")  # type: ignore[no-any-return]
    return llm.with_structured_output(schema)  # type: ignore[no-any-return]


def ensure_not_refused(message: AIMessage) -> AIMessage:
    """Lanza LLMError si el modelo se negó (stop_reason='refusal') aun después del fallback.

    Siempre se revisa `stop_reason` antes de usar el contenido: una negativa
    llega con HTTP 200 y un cuerpo vacío o parcial.
    """
    metadata = message.response_metadata or {}
    if metadata.get("stop_reason") == "refusal":
        categoria = (metadata.get("stop_details") or {}).get("category")
        raise LLMError("El modelo declinó responder esta consulta.", details={"category": categoria})
    return message


@dataclass(frozen=True)
class LLMBundle:
    """Los modelos de cada agente. Se inyectan en build_graph(); en los tests son simulados."""

    supervisor: Any
    synthesizer: Any
    researcher: Any
    requirements: Any
    eligibility: Any
    judge: Any

    @classmethod
    def from_settings(cls, settings: Settings | None = None) -> LLMBundle:
        settings = settings or get_settings()
        sonnet = create_chat_model("supervisor", settings)
        sintetizador = (
            sonnet
            if settings.synthesizer_model == settings.supervisor_model
            else create_chat_model("synthesizer", settings)
        )
        haiku = create_chat_model("specialist", settings)
        juez = haiku if settings.judge_model == settings.specialist_model else create_chat_model("judge", settings)
        return cls(
            supervisor=sonnet,
            synthesizer=sintetizador,
            researcher=haiku,
            requirements=haiku,
            eligibility=haiku,
            judge=juez,
        )

    @classmethod
    def empty(cls) -> LLMBundle:
        """Sin modelos: solo para dibujar el grafo (export a Mermaid) sin API keys."""
        return cls(None, None, None, None, None, None)


def estimate_cost_usd(
    model: str, input_tokens: int, output_tokens: int, settings: Settings | None = None
) -> float | None:
    """Costo en USD según la tabla de precios configurada. None si el modelo no tiene precio cargado."""
    settings = settings or get_settings()
    precios = settings.model_prices_usd_per_mtok
    # La API puede responder con el ID y un sufijo de versión: se busca el prefijo más largo.
    candidatos = [k for k in precios if model == k or model.startswith(f"{k}-")]
    if not candidatos:
        return None
    precio = precios[max(candidatos, key=len)]
    entrada, salida = precio
    return round((input_tokens * entrada + output_tokens * salida) / 1_000_000, 6)
