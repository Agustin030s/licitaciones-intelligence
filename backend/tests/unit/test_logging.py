"""Logging JSON: contexto por ContextVars, extras y redacción de secretos."""

from __future__ import annotations

import io
import json
import logging
from collections.abc import Callable, Iterator

import pytest

from backend.core.errors import ExternalServiceError, describe_exception
from backend.core.logging_setup import configure_logging, log_context, redact


@pytest.fixture
def capturar() -> Iterator[Callable[[], list[dict]]]:
    # Buffer propio en vez de capsys: el plugin de logging de pytest restaura nivel y handlers
    # del logger raíz entre fases. Se configura de forma diferida, dentro del cuerpo del test.
    buffer = io.StringIO()
    raiz = logging.getLogger()
    previos, nivel = raiz.handlers[:], raiz.level

    def _leer() -> list[dict]:
        return [json.loads(linea) for linea in buffer.getvalue().splitlines() if linea.strip()]

    def _configurar() -> None:
        configure_logging("DEBUG", json_output=True, stream=buffer)

    _leer.configurar = _configurar  # type: ignore[attr-defined]
    yield _leer
    raiz.handlers, raiz.level = previos, nivel


def test_json_con_contexto_y_extras(capturar) -> None:  # type: ignore[no-untyped-def]
    capturar.configurar()
    log = logging.getLogger("prueba")
    with log_context(request_id="req-1", run_id="run-9"):
        log.info("run encolado", extra={"queue_len": 3})
    log.info("fuera de contexto")
    dentro, fuera = capturar()
    assert dentro["msg"] == "run encolado"
    assert dentro["request_id"] == "req-1" and dentro["run_id"] == "run-9"
    assert dentro["queue_len"] == 3
    assert "request_id" not in fuera


def test_redacta_keys_en_mensajes(capturar) -> None:  # type: ignore[no-untyped-def]
    capturar.configurar()
    logging.getLogger("prueba").warning("falló con key %s", "sk-ant-api03-abcdefghijklmnop")
    (registro,) = capturar()
    assert "abcdefghijklmnop" not in registro["msg"]
    assert "***REDACTED***" in registro["msg"]


def test_redact_formatos_conocidos() -> None:
    texto = "voyage pa-abcdefghijklmnopqrstuvwxyz pinecone pcsk_123456789 auth Bearer abcdefghijklmnopqrstu"
    limpio = redact(texto)
    assert "pa-abcdefghij" not in limpio and "pcsk_1234" not in limpio and "Bearer abcdef" not in limpio


def test_contexto_desconocido_falla() -> None:
    with pytest.raises(ValueError), log_context(usuario="x"):
        pass


def test_describe_exception_sin_secretos_ni_traceback() -> None:
    class APIStatusErrorFalso(Exception):
        status_code = 429

    assert describe_exception(APIStatusErrorFalso("x"))[0] == "provider_rate_limited"
    assert describe_exception(TimeoutError())[0] == "run_timeout"
    assert describe_exception(ExternalServiceError("Redis caído")) == ("external_service_error", "Redis caído")
    codigo, mensaje = describe_exception(KeyError("sk-ant-secreta"))
    assert codigo == "unexpected_error" and "sk-ant" not in mensaje
