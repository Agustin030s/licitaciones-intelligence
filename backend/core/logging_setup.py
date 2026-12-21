"""Logging estructurado (JSON) con contexto de request y de run.

- El contexto (`request_id`, `run_id`, `thread_id`) vive en ContextVars: el
  middleware de la API y el worker lo fijan una vez y TODOS los logs de esa
  tarea asyncio lo llevan, sin pasarlo de función en función.
- `SecretRedactionFilter` es la última barrera: si un valor con forma de key
  llega a un mensaje (p. ej. dentro de un error del SDK), se enmascara.
- Sin dependencias extra: un Formatter de la biblioteca estándar alcanza.
"""

from __future__ import annotations

import json
import logging
import re
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any, TextIO

request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)
run_id_var: ContextVar[str | None] = ContextVar("run_id", default=None)
thread_id_var: ContextVar[str | None] = ContextVar("thread_id", default=None)

_CONTEXT_VARS: dict[str, ContextVar[str | None]] = {
    "request_id": request_id_var,
    "run_id": run_id_var,
    "thread_id": thread_id_var,
}

# Formatos de key conocidos (Anthropic, OpenAI, Voyage, Pinecone, LangSmith) y "Bearer ...".
_SECRET_PATTERNS = re.compile(
    r"(sk-ant-[A-Za-z0-9_\-]{8,}|sk-[A-Za-z0-9_\-]{20,}|pa-[A-Za-z0-9_\-]{20,}"
    r"|pcsk_[A-Za-z0-9_\-]{8,}|lsv2_[A-Za-z0-9_\-]{8,}|Bearer\s+[A-Za-z0-9._\-]{16,})"
)
_REDACTED = "***REDACTED***"

# Atributos estándar de LogRecord: todo lo demás que llegue por `extra=` va al JSON.
_STD_ATTRS = frozenset(vars(logging.makeLogRecord({})).keys()) | {"message", "asctime", "taskName"}


def redact(texto: str) -> str:
    """Enmascara cualquier subcadena con forma de API key."""
    return _SECRET_PATTERNS.sub(_REDACTED, texto)


class ContextFilter(logging.Filter):
    """Copia el contexto de las ContextVars en cada registro."""

    def filter(self, record: logging.LogRecord) -> bool:
        for nombre, var in _CONTEXT_VARS.items():
            if getattr(record, nombre, None) is None:
                setattr(record, nombre, var.get())
        return True


class SecretRedactionFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        mensaje = record.getMessage()
        limpio = redact(mensaje)
        if limpio != mensaje:
            record.msg, record.args = limpio, None
        return True


class JsonFormatter(logging.Formatter):
    """Un objeto JSON por línea: ts, level, logger, msg, contexto, extras y excepción."""

    def format(self, record: logging.LogRecord) -> str:
        datos: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        for nombre in _CONTEXT_VARS:
            valor = getattr(record, nombre, None)
            if valor:
                datos[nombre] = valor
        for clave, valor in record.__dict__.items():
            if clave not in _STD_ATTRS and clave not in _CONTEXT_VARS and not clave.startswith("_"):
                datos[clave] = valor
        if record.exc_info:
            # El traceback queda en el log del servidor; nunca viaja al cliente.
            datos["exc"] = redact(self.formatException(record.exc_info))
        return json.dumps(datos, ensure_ascii=False, default=str)


class TextFormatter(logging.Formatter):
    """Formato legible para desarrollo, con el contexto entre corchetes."""

    def __init__(self) -> None:
        super().__init__("%(asctime)s %(levelname)-7s %(name)s%(ctx)s: %(message)s", "%H:%M:%S")

    def format(self, record: logging.LogRecord) -> str:
        partes = [f"{n}={getattr(record, n)}" for n in _CONTEXT_VARS if getattr(record, n, None)]
        setattr(record, "ctx", f" [{' '.join(partes)}]" if partes else "")  # noqa: B010 (atributo dinámico)
        return super().format(record)


def configure_logging(level: str = "INFO", *, json_output: bool = True, stream: TextIO | None = None) -> None:
    """Configura el logger raíz. Idempotente: se puede llamar desde la API, el worker y los scripts."""
    handler = logging.StreamHandler(stream or sys.stdout)
    handler.setFormatter(JsonFormatter() if json_output else TextFormatter())
    handler.addFilter(ContextFilter())
    handler.addFilter(SecretRedactionFilter())
    raiz = logging.getLogger()
    raiz.handlers = [handler]
    raiz.setLevel(level)
    # Librerías ruidosas: sus requests HTTP de bajo nivel no aportan en INFO.
    for ruidoso in ("httpx", "httpcore", "urllib3", "chromadb.telemetry", "opentelemetry"):
        logging.getLogger(ruidoso).setLevel(logging.WARNING)


@contextmanager
def log_context(**valores: str | None) -> Iterator[None]:
    """Fija request_id / run_id / thread_id mientras dure el bloque y los restaura al salir."""
    tokens = []
    for nombre, valor in valores.items():
        if nombre not in _CONTEXT_VARS:
            raise ValueError(f"Contexto de log desconocido: {nombre}")
        tokens.append((_CONTEXT_VARS[nombre], _CONTEXT_VARS[nombre].set(valor)))
    try:
        yield
    finally:
        for var, token in reversed(tokens):
            var.reset(token)
