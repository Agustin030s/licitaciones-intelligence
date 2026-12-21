"""Configuración: defaults, lectura del entorno, validaciones cruzadas y secretos."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from pydantic import ValidationError

from backend.core.config import PROJECT_ROOT, Settings


def test_defaults_respetan_la_politica_de_proveedores(settings: Settings) -> None:
    assert settings.llm_provider == "anthropic"
    assert settings.model_for("supervisor") == "claude-sonnet-5-5"
    assert settings.model_for("synthesizer") == "claude-sonnet-5-5"
    assert settings.model_for("specialist") == "claude-haiku-5-5"
    assert settings.model_for("judge") == "claude-haiku-5-5"
    assert settings.embedding_model.startswith("voyage-")
    assert (settings.chunk_size_tokens, settings.chunk_overlap_tokens, settings.retrieval_top_k) == (600, 80, 5)


def test_lee_variables_de_entorno(env: Callable[..., None]) -> None:
    env(SUPERVISOR_MODEL="claude-opus-5-5", MAX_STEPS="20", RETRIEVAL_MODE="hybrid_rerank", RERANK_CANDIDATES="30")
    s = Settings(_env_file=None)  # type: ignore[call-arg]
    assert s.supervisor_model == "claude-opus-5-5"
    assert s.max_steps == 20
    assert s.retrieval_mode == "hybrid_rerank" and s.rerank_candidates == 30


def test_variable_vacia_usa_el_default(env: Callable[..., None]) -> None:
    # En .env.example muchas variables están como "VAR=": no deben romper la validación.
    env(SUPERVISOR_EFFORT="", ANTHROPIC_API_KEY="", MAX_STEPS="")
    s = Settings(_env_file=None)  # type: ignore[call-arg]
    assert s.supervisor_effort is None
    assert s.anthropic_api_key is None
    assert s.max_steps == 14


def test_cors_acepta_lista_separada_por_comas(env: Callable[..., None]) -> None:
    env(CORS_ORIGINS="http://a.test, http://b.test")
    assert Settings(_env_file=None).cors_origins == ["http://a.test", "http://b.test"]  # type: ignore[call-arg]


def test_rutas_relativas_se_resuelven_desde_la_raiz(env: Callable[..., None]) -> None:
    env(CHROMA_DIR="./vector_store/chroma")
    assert Settings(_env_file=None).chroma_dir == (PROJECT_ROOT / "vector_store" / "chroma").resolve()  # type: ignore[call-arg]


def test_secretos_no_aparecen_en_repr(make_settings: Callable[..., Settings]) -> None:
    s = make_settings(anthropic_api_key="sk-ant-secreto-de-prueba-123456")
    assert "sk-ant-secreto" not in repr(s)
    assert "sk-ant-secreto" not in s.model_dump_json()
    assert s.anthropic_api_key is not None
    assert s.anthropic_api_key.get_secret_value() == "sk-ant-secreto-de-prueba-123456"


@pytest.mark.parametrize(
    ("overrides", "mensaje"),
    [
        ({"chunk_overlap_tokens": 600}, "CHUNK_OVERLAP_TOKENS"),
        ({"redis_block_timeout_s": 5.0}, "REDIS_BLOCK_TIMEOUT_S"),
        ({"min_grounding_score": 2, "min_judge_score": 3}, "MIN_GROUNDING_SCORE"),
        ({"retrieval_fetch_k": 3}, "RETRIEVAL_FETCH_K"),
        ({"vector_store": "pinecone"}, "PINECONE_INDEX"),
        ({"llm_provider": "gemini"}, "llm_provider"),
        ({"supervisor_effort": "turbo"}, "supervisor_effort"),
    ],
)
def test_validaciones_cruzadas(make_settings: Callable[..., Settings], overrides: dict, mensaje: str) -> None:
    with pytest.raises(ValidationError, match=mensaje):
        make_settings(**overrides)


def test_pesos_hibridos_suman_uno(make_settings: Callable[..., Settings]) -> None:
    bm25, vector = make_settings(hybrid_weight_bm25=0.3).hybrid_weights
    assert bm25 + vector == pytest.approx(1.0)


def test_modelos_openai_solo_con_ese_proveedor(make_settings: Callable[..., Settings]) -> None:
    s = make_settings(llm_provider="openai")
    assert s.model_for("supervisor") == s.openai_supervisor_model
    assert s.model_for("judge") == s.openai_specialist_model


def test_api_prefix_se_normaliza(make_settings: Callable[..., Settings]) -> None:
    assert make_settings(api_prefix="api/v1/").api_prefix == "/api/v1"
