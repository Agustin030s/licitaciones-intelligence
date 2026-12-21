"""Errores uniformes: TODO error de la API sale como problem+json (RFC 9457).

Nunca viaja un traceback al cliente: el detalle queda en el log, con el mismo
request_id que el cliente ve en la respuesta (y en el header X-Request-ID).
"""

from __future__ import annotations

import logging
from typing import Any, cast

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ExceptionHandler

from backend.app.schemas.common import PROBLEM_MEDIA_TYPE, FieldError, Problem
from backend.core.errors import AppError, RateLimitedError

logger = logging.getLogger(__name__)

PROBLEM_BASE = "https://licitaciones-intelligence.dev/problems/"


def problem_response(
    request: Request,
    *,
    status: int,
    title: str,
    code: str,
    detail: str | None = None,
    errors: list[FieldError] | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    rid = getattr(request.state, "request_id", None)
    cuerpo = Problem(
        type=f"{PROBLEM_BASE}{code}",
        title=title,
        status=status,
        detail=detail,
        instance=request.url.path,
        code=code,
        request_id=rid,
        errors=errors,
    )
    encabezados = dict(headers or {})
    if rid:
        encabezados["X-Request-ID"] = rid
    return JSONResponse(
        cuerpo.model_dump(exclude_none=True), status_code=status, media_type=PROBLEM_MEDIA_TYPE, headers=encabezados
    )


async def _app_error(request: Request, exc: AppError) -> JSONResponse:
    headers = None
    if isinstance(exc, RateLimitedError):
        headers = {"Retry-After": str(exc.details.get("retry_after", 60))}
    if exc.status >= 500:
        logger.warning("Error %s en %s: %s", exc.code, request.url.path, exc.message)
    return problem_response(
        request, status=exc.status, title=exc.title, code=exc.code, detail=exc.message, headers=headers
    )


async def _validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    errores = [
        FieldError(
            loc=[str(p) if not isinstance(p, int) else p for p in e.get("loc", ())], msg=e["msg"], type=e["type"]
        )
        for e in exc.errors()
    ]
    return problem_response(
        request,
        status=422,
        title="Datos inválidos",
        code="validation_error",
        detail="El pedido no cumple el esquema: revisá `errors`.",
        errors=errores,
    )


async def _http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    codigos: dict[int, tuple[str, str]] = {
        404: ("not_found", "Recurso no encontrado"),
        405: ("method_not_allowed", "Método no permitido"),
    }
    code, title = codigos.get(exc.status_code, ("http_error", "Error HTTP"))
    headers: dict[str, Any] | None = getattr(exc, "headers", None)
    return problem_response(
        request, status=exc.status_code, title=title, code=code, detail=str(exc.detail), headers=headers
    )


async def _unexpected_error(request: Request, exc: Exception) -> JSONResponse:
    # El traceback va al log (con request_id); al cliente, un mensaje genérico.
    logger.exception("Error no controlado en %s %s", request.method, request.url.path)
    return problem_response(
        request,
        status=500,
        title="Error interno",
        code="internal_error",
        detail="Ocurrió un error inesperado. Buscá el request_id en los logs del servidor.",
    )


def install_error_handlers(app: FastAPI) -> None:
    # Starlette despacha cada handler solo con su tipo de excepción; el cast es para mypy.
    app.add_exception_handler(AppError, cast(ExceptionHandler, _app_error))
    app.add_exception_handler(RequestValidationError, cast(ExceptionHandler, _validation_error))
    app.add_exception_handler(StarletteHTTPException, cast(ExceptionHandler, _http_error))
    app.add_exception_handler(Exception, _unexpected_error)
