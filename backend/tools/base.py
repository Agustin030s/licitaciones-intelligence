"""Piezas comunes de las herramientas de los agentes.

Regla de capas: las herramientas NO conocen el grafo (no importan langgraph ni
backend.agents). Reciben sus dependencias por constructor y devuelven modelos
Pydantic, así se testean solas, sin LLM.

Por qué `response_format="content_and_artifact"`: LangChain convierte en texto lo
que devuelve una herramienta. Un modelo Pydantic se volvería su `repr()`, que es
ilegible para el LLM. Con content_and_artifact cada herramienta devuelve:
- content: el JSON del resultado (lo que LEE el LLM);
- artifact: el objeto Pydantic (lo que USA el código del agente para verificar
  citas y armar los artefactos del estado, sin re-parsear texto).
"""

from __future__ import annotations

import logging

from pydantic import BaseModel

from backend.core.errors import ConfigError, ExternalServiceError, describe_exception

logger = logging.getLogger(__name__)


class ToolOutput(BaseModel):
    """Base de toda salida de herramienta: un error del PEDIDO se informa, no se lanza.

    Si una herramienta lanzara una excepción, el bucle ReAct se cortaría. Con
    ok=False el LLM lee el motivo y puede corregir los argumentos o seguir.
    Excepción: una falla de INFRAESTRUCTURA (ver `es_falla_de_infraestructura`).
    """

    ok: bool = True
    error: str | None = None


def como_resultado[T: ToolOutput](salida: T) -> tuple[str, T]:
    """(content, artifact) para una herramienta con response_format="content_and_artifact"."""
    return salida.model_dump_json(exclude_none=True), salida


def error_de_herramienta[T: ToolOutput](tipo: type[T], herramienta: str, exc: BaseException, **campos: object) -> T:
    """Convierte una excepción en una salida ok=False con un mensaje claro (sin traceback ni secretos).

    Una falla de infraestructura NO se convierte: se vuelve a lanzar y el run termina en FAILED.
    """
    if es_falla_de_infraestructura(exc):
        raise exc
    codigo, mensaje = describe_exception(exc)
    logger.warning("La herramienta %s falló (%s): %s", herramienta, codigo, mensaje)
    return tipo(ok=False, error=mensaje, **campos)


def es_falla_de_infraestructura(exc: BaseException) -> bool:
    """¿El vector store, los embeddings, Redis o la configuración están caídos?

    Eso no lo arregla el LLM cambiando la consulta: si se le informara como ok=False,
    respondería "no encontré información" sobre un corpus que no consultó, una
    respuesta sin fundamento que parece válida. Es mejor que el run falle con el
    tipo de error real (y la traza en ERROR) que entregar algo así.
    """
    return isinstance(exc, ExternalServiceError | ConfigError)
