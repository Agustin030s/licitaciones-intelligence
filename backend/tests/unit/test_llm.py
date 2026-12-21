"""Fábrica de LLM: modelo por rol, sin temperature, json_schema, keys y OpenAI diferido."""

from __future__ import annotations

import builtins
from collections.abc import Callable
from typing import Any

import pytest
from langchain_core.messages import AIMessage

from backend.core.config import Settings
from backend.core.errors import ConfigError, LLMError
from backend.core.llm import (
    REFUSAL_FALLBACK_BETA,
    LLMBundle,
    create_chat_model,
    ensure_not_refused,
    estimate_cost_usd,
    structured,
)

KEY = "sk-ant-test-0000000000000000"


def test_sin_key_falla_con_config_error(settings: Settings) -> None:
    with pytest.raises(ConfigError, match="ANTHROPIC_API_KEY"):
        create_chat_model("supervisor", settings)


def test_cada_rol_recibe_su_modelo(make_settings: Callable[..., Settings]) -> None:
    s = make_settings(anthropic_api_key=KEY)
    assert create_chat_model("supervisor", s).model == "claude-sonnet-5-5"  # type: ignore[attr-defined]
    assert create_chat_model("specialist", s).model == "claude-haiku-5-5"  # type: ignore[attr-defined]


def test_nunca_se_envia_temperature(make_settings: Callable[..., Settings]) -> None:
    llm = create_chat_model("judge", make_settings(anthropic_api_key=KEY))
    assert llm.temperature is None  # type: ignore[attr-defined]
    params = llm._get_request_payload([("user", "hola")])  # type: ignore[attr-defined]
    assert "temperature" not in params


def test_key_explicita_y_fallback_de_negativas(make_settings: Callable[..., Settings]) -> None:
    llm: Any = create_chat_model("supervisor", make_settings(anthropic_api_key=KEY))
    assert llm.anthropic_api_key.get_secret_value() == KEY
    assert llm.betas == [REFUSAL_FALLBACK_BETA]
    assert llm.model_kwargs == {"fallbacks": "default"}


def test_fallback_desactivable_y_effort_configurable(make_settings: Callable[..., Settings]) -> None:
    s = make_settings(anthropic_api_key=KEY, anthropic_refusal_fallback=False, specialist_effort="low")
    llm: Any = create_chat_model("specialist", s)
    assert llm.betas is None
    assert llm.reasoning_effort == "low"


def test_structured_usa_json_schema_con_anthropic(settings: Settings) -> None:
    llamadas: list[dict[str, Any]] = []

    class LLMFalso:
        def with_structured_output(self, schema: type, **kwargs: Any) -> str:
            llamadas.append(kwargs)
            return "runnable"

    structured(LLMFalso(), dict, settings)
    assert llamadas == [{"method": "json_schema"}]


def test_openai_se_importa_de_forma_diferida(
    make_settings: Callable[..., Settings], monkeypatch: pytest.MonkeyPatch
) -> None:
    importar = builtins.__import__

    def sin_openai(nombre: str, *args: Any, **kwargs: Any) -> Any:
        if nombre.startswith("langchain_openai"):
            raise ImportError(nombre)
        return importar(nombre, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", sin_openai)
    with pytest.raises(ConfigError, match="langchain-openai"):
        create_chat_model("supervisor", make_settings(llm_provider="openai", openai_api_key="sk-x"))


def test_bundle_reutiliza_instancias_por_modelo(make_settings: Callable[..., Settings]) -> None:
    bundle = LLMBundle.from_settings(make_settings(anthropic_api_key=KEY))
    assert bundle.supervisor is bundle.synthesizer
    assert bundle.researcher is bundle.requirements is bundle.eligibility is bundle.judge
    assert LLMBundle.empty().supervisor is None


def test_negativa_del_modelo_se_convierte_en_error() -> None:
    ok = AIMessage(content="hola", response_metadata={"stop_reason": "end_turn"})
    assert ensure_not_refused(ok) is ok
    negada = AIMessage(content="", response_metadata={"stop_reason": "refusal", "stop_details": {"category": "cyber"}})
    with pytest.raises(LLMError) as info:
        ensure_not_refused(negada)
    assert info.value.details == {"category": "cyber"}


def test_costo_estimado(settings: Settings) -> None:
    # Sonnet 5.5: 2 USD/MTok de entrada, 10 USD/MTok de salida.
    assert estimate_cost_usd("claude-sonnet-5-5", 1_000_000, 100_000, settings) == pytest.approx(3.0)
    assert estimate_cost_usd("modelo-sin-precio", 10, 10, settings) is None
