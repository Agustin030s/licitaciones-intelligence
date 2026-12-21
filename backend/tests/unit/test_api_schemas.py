"""Esquemas HTTP: validación de entrada, ejemplos en el OpenAPI y problem+json."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from backend.app.schemas.common import PROBLEM_MEDIA_TYPE, Problem, problem_responses
from backend.app.schemas.runs import MAX_MESSAGE_CHARS, ApprovalRequest, RunCreate
from backend.app.schemas.threads import ThreadCreate


def test_run_create_normaliza_espacios() -> None:
    assert RunCreate(message="  ¿Qué   garantía\n piden?  ").message == "¿Qué garantía piden?"


@pytest.mark.parametrize(
    "payload",
    [
        {"message": "  "},
        {"message": "x" * (MAX_MESSAGE_CHARS + 1)},
        {"message": "hola mundo", "licitacion_id": "../../etc/passwd"},
    ],
)
def test_run_create_invalido(payload: dict) -> None:
    with pytest.raises(ValidationError):
        RunCreate.model_validate(payload)


def test_approval_exige_aprobador() -> None:
    with pytest.raises(ValidationError):
        ApprovalRequest(approved=True, approver="  ")


def test_thread_title_vacio_es_none() -> None:
    assert ThreadCreate(title="   ").title is None


def test_ejemplos_en_el_openapi() -> None:
    assert RunCreate.model_json_schema()["properties"]["message"]["examples"]
    assert Problem.model_json_schema()["examples"][0]["status"] == 409


def test_problem_responses_documenta_media_type() -> None:
    respuestas = problem_responses(404, 409)
    assert set(respuestas) == {404, 409}
    assert PROBLEM_MEDIA_TYPE in respuestas[404]["content"]
