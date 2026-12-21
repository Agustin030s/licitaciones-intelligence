"""Inyección de dependencias de la API.

Los routers reciben el servicio y la configuración por `Depends`: no crean
clientes ni leen variables de entorno. En los tests, create_app() recibe un
runtime con fakeredis y LLMs simulados, y los routers no se enteran.
"""

from __future__ import annotations

import secrets
from typing import Annotated

from fastapi import Depends, Header, Request

from backend.core.config import Settings
from backend.core.errors import AppError, AuthError, RateLimitedError
from backend.domain.runs import FaultKind
from backend.services.run_service import RunService
from backend.services.runtime import Runtime


class BadRequestError(AppError):
    code = "bad_request"
    status = 400
    title = "Pedido inválido"


def get_runtime(request: Request) -> Runtime:
    runtime: Runtime = request.app.state.runtime
    return runtime


def get_service(request: Request) -> RunService:
    service: RunService = request.app.state.service
    return service


def get_settings_dep(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


ServiceDep = Annotated[RunService, Depends(get_service)]
RuntimeDep = Annotated[Runtime, Depends(get_runtime)]
SettingsDep = Annotated[Settings, Depends(get_settings_dep)]


def request_id(request: Request) -> str | None:
    rid: str | None = getattr(request.state, "request_id", None)
    return rid


def client_ip(request: Request) -> str:
    """IP del cliente para el rate limit. Detrás del nginx del frontend todos los pedidos
    llegan con la IP del proxy: para un despliegue real, leer X-Forwarded-For de un proxy confiable."""
    return request.client.host if request.client else "desconocida"


async def require_approval_key(
    settings: SettingsDep,
    x_approval_key: Annotated[
        str | None, Header(description="Clave de aprobación (APPROVAL_API_KEY del .env).")
    ] = None,
) -> None:
    """Protege POST /approval. compare_digest: comparación en tiempo constante (sin filtrar,
    por lo que tarda la respuesta, cuántos caracteres de la clave son correctos)."""
    esperada = settings.approval_api_key.get_secret_value() if settings.approval_api_key else ""
    if not esperada:
        raise AuthError("Las aprobaciones están deshabilitadas: configurá APPROVAL_API_KEY en el .env.")
    if not x_approval_key or not secrets.compare_digest(x_approval_key.encode(), esperada.encode()):
        raise AuthError("Falta el header X-Approval-Key o no es válido.")


async def rate_limit_runs(request: Request, runtime: RuntimeDep) -> None:
    """Límite simple por IP en POST /runs (ventana fija de 1 minuto, en Redis)."""
    permitido, espera = await runtime.rate_limiter.hit(f"runs:{client_ip(request)}")
    if not permitido:
        raise RateLimitedError(
            f"Superaste el límite de {runtime.settings.rate_limit_runs_per_minute} runs por minuto. "
            f"Probá de nuevo en {espera} s.",
            details={"retry_after": espera},
        )


def fault_injection(
    settings: SettingsDep,
    x_fault_injection: Annotated[
        str | None,
        Header(description="Solo con ENABLE_FAULT_INJECTION=true: `vector_store` simula el vector store caído."),
    ] = None,
) -> FaultKind | None:
    if not x_fault_injection:
        return None
    if not settings.enable_fault_injection:
        raise BadRequestError("X-Fault-Injection está deshabilitado (ENABLE_FAULT_INJECTION=false).")
    if x_fault_injection != "vector_store":
        raise BadRequestError("X-Fault-Injection solo admite 'vector_store'.")
    return "vector_store"
