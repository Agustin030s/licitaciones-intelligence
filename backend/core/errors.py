"""Jerarquía de errores del sistema.

Cada error sabe su `code` estable (lo ve el cliente en problem+json y queda en
los logs y las trazas), su status HTTP y si tiene sentido reintentarlo. La API
traduce cualquier `AppError` a problem+json sin tracebacks (ver app/main.py);
el worker lo guarda en el run como `ErrorInfo(type=code, message=...)`.
"""

from __future__ import annotations

from typing import Any, ClassVar


class AppError(Exception):
    """Base de los errores propios. El mensaje es apto para mostrar al usuario."""

    code: ClassVar[str] = "internal_error"
    status: ClassVar[int] = 500
    title: ClassVar[str] = "Error interno"
    retryable: ClassVar[bool] = False

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.details = details or {}


class ConfigError(AppError):
    """Falta una key, un paquete o un índice. No se arregla reintentando."""

    code = "config_error"
    title = "Error de configuración"


class NotFoundError(AppError):
    code = "not_found"
    status = 404
    title = "Recurso no encontrado"


class ConflictError(AppError):
    """La operación no es válida en el estado actual (p. ej. aprobar un run que no espera aprobación)."""

    code = "conflict"
    status = 409
    title = "Conflicto de estado"


class InvalidTransitionError(ConflictError):
    code = "invalid_transition"
    title = "Transición de estado inválida"


class AuthError(AppError):
    code = "unauthorized"
    status = 401
    title = "No autorizado"


class RateLimitedError(AppError):
    code = "rate_limited"
    status = 429
    title = "Demasiadas solicitudes"
    retryable = True


class ExternalServiceError(AppError):
    """Falla de una dependencia externa (LLM, embeddings, vector store, Redis)."""

    code = "external_service_error"
    status = 502
    title = "Falla de un servicio externo"
    retryable = True


class LLMError(ExternalServiceError):
    code = "llm_error"
    title = "Falla del proveedor de LLM"


class EmbeddingError(ExternalServiceError):
    code = "embedding_error"
    title = "Falla del proveedor de embeddings"


class VectorStoreError(ExternalServiceError):
    code = "vector_store_error"
    title = "Falla del vector store"


class StorageError(ExternalServiceError):
    code = "storage_error"
    title = "Falla del almacenamiento (Redis)"


class RunTimeoutError(AppError):
    code = "run_timeout"
    status = 504
    title = "El run superó el tiempo máximo"


def describe_exception(exc: BaseException) -> tuple[str, str]:
    """Traduce cualquier excepción a (code, mensaje claro) sin traceback ni secretos.

    Se usa en el worker (FAILED) y en el handler genérico de la API. Los errores
    de los SDKs se reconocen por atributos (`status_code`) y por el nombre de la
    clase, para no importar cada SDK acá.
    """
    if isinstance(exc, AppError):
        return exc.code, exc.message
    nombre = type(exc).__name__
    if nombre == "GraphRecursionError":
        return "recursion_limit", "El grafo superó el límite de pasos (RECURSION_LIMIT) sin terminar."
    if isinstance(exc, TimeoutError):
        return RunTimeoutError.code, "El run superó el tiempo máximo (RUN_TIMEOUT_S)."
    estado = getattr(exc, "status_code", None)
    if estado == 401 or "Authentication" in nombre:
        return "auth_error", "Una API key es inválida o no tiene permisos. Revisá el .env."
    if estado == 404:
        return "model_not_found", "El modelo configurado no existe. Revisá los *_MODEL del .env."
    if estado == 429 or "RateLimit" in nombre:
        return "provider_rate_limited", "El proveedor aplicó un límite de peticiones. Probá en unos minutos."
    if isinstance(estado, int) and estado >= 500:
        return "provider_unavailable", f"El proveedor respondió con un error {estado}. Probá más tarde."
    if "Connection" in nombre or "Timeout" in nombre:
        return "connection_error", "No se pudo conectar con un servicio externo (red o timeout)."
    return "unexpected_error", f"Error inesperado ({nombre}). El detalle quedó en el log."
