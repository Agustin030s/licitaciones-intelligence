"""Esquemas HTTP comunes: errores en formato problem+json (RFC 9457)."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

PROBLEM_MEDIA_TYPE = "application/problem+json"


class FieldError(BaseModel):
    loc: list[str | int]
    msg: str
    type: str


class Problem(BaseModel):
    """Cuerpo uniforme de TODOS los errores de la API. Nunca incluye tracebacks."""

    type: str = Field(default="about:blank", description="URI que identifica el tipo de problema.")
    title: str
    status: int
    detail: str | None = None
    instance: str | None = Field(default=None, description="Ruta del request que falló.")
    code: str = Field(description="Código estable del error (útil para el frontend y las alertas).")
    request_id: str | None = Field(default=None, description="Igual al header X-Request-ID: buscalo en los logs.")
    errors: list[FieldError] | None = None

    model_config = {
        "json_schema_extra": {
            "examples": [
                {
                    "type": "https://licitaciones-intelligence.dev/problems/conflict",
                    "title": "Conflicto de estado",
                    "status": 409,
                    "detail": "El run no está esperando aprobación (estado actual: RUNNING).",
                    "instance": "/api/v1/runs/run_01J.../approval",
                    "code": "conflict",
                    "request_id": "6f1c2b0e9a7d4c1e",
                }
            ]
        }
    }


def problem_responses(*codigos: int) -> dict[int | str, dict[str, Any]]:
    """Documenta en el OpenAPI las respuestas de error de un endpoint con el modelo Problem."""
    return {codigo: {"model": Problem, "content": {PROBLEM_MEDIA_TYPE: {}}} for codigo in codigos}
