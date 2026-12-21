"""Observabilidad: trazas (Phoenix por defecto, LangSmith opcional) y uso/costo por run.

Qué se traza:
- Automático (OpenInference, LangChainInstrumentor): cada nodo del grafo, cada
  llamada al LLM (modelo + tokens: Phoenix calcula el costo), cada herramienta y
  cada retriever. Así se ve el árbol agente → herramienta → retriever → LLM.
- Propio (este módulo): el span raíz `run.execute` de cada tramo de un run y
  spans para el worker, el job store, el event bus y la decisión de criticidad.
  Todos llevan `session.id = thread_id`: en Phoenix, una conversación agrupa sus
  runs, y un run con HITL agrupa sus dos tramos (pausa y reanudación).

Regla de oro: la observabilidad NUNCA tumba el servicio. Si Phoenix no está, la
API y el worker arrancan igual, lo avisan en el log y en /health.
"""

from __future__ import annotations

import functools
import inspect
import json
import logging
import os
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass
from typing import Any, ParamSpec, TypeVar, cast

from opentelemetry import trace
from opentelemetry.trace import Span, Status, StatusCode

from backend.core.config import Settings
from backend.core.llm import estimate_cost_usd
from backend.domain.runs import ModelUsage, Usage

logger = logging.getLogger(__name__)

TRACER_NAME = "licitaciones-intelligence"
P = ParamSpec("P")
R = TypeVar("R")


# ---------------------------------------------------------------------------
# Inicialización
# ---------------------------------------------------------------------------
@dataclass
class ObservabilityState:
    backend: str
    active: bool
    detail: str
    provider: Any = None  # TracerProvider (para el flush al apagar)

    def shutdown(self) -> None:
        """Envía los spans que quedaron en el buffer antes de cerrar el proceso."""
        if self.provider is None:
            return
        try:
            self.provider.shutdown()
        except Exception:  # apagar nunca debe fallar
            logger.debug("Error al cerrar el TracerProvider", exc_info=True)


async def phoenix_reachable(settings: Settings, timeout_s: float = 1.0) -> tuple[bool, str]:
    """¿Responde Phoenix? httpx ASÍNCRONO: un health check no puede bloquear el event loop."""
    import httpx

    url = f"{settings.phoenix_collector_endpoint.rstrip('/')}/healthz"
    try:
        async with httpx.AsyncClient(timeout=timeout_s) as cliente:
            respuesta = await cliente.get(url)
        return respuesta.status_code < 500, f"{url} -> HTTP {respuesta.status_code}"
    except httpx.HTTPError as exc:
        return False, f"{url} no responde ({type(exc).__name__})"


async def init_observability(settings: Settings) -> ObservabilityState:
    """Se llama UNA vez por proceso (lifespan de la API y arranque del worker).

    Cualquier error se registra y devuelve un estado inactivo: el servicio sigue.
    """
    backend = settings.observability_backend
    try:
        if backend == "phoenix":
            return await _init_phoenix(settings)
        if backend == "langsmith":
            return _init_langsmith(settings)
        return ObservabilityState(backend, False, "desactivada (OBSERVABILITY_BACKEND=none)")
    except Exception as exc:  # la observabilidad nunca tumba el servicio
        logger.warning("No se pudo activar la observabilidad (%s): %s. Se sigue sin trazas.", backend, exc)
        return ObservabilityState(backend, False, f"error al inicializar: {type(exc).__name__}")


async def _init_phoenix(settings: Settings) -> ObservabilityState:
    from openinference.instrumentation.langchain import LangChainInstrumentor
    from phoenix.otel import register

    accesible, detalle = await phoenix_reachable(settings)
    if not accesible:
        # Se registra igual: si Phoenix se levanta después, las trazas empiezan a llegar.
        logger.warning("Phoenix no está accesible (%s). Las trazas se pierden hasta que responda.", detalle)
    proveedor = register(
        # Endpoint CON ruta => OTLP sobre HTTP (puerto 6006). Sin ruta, register() asume
        # gRPC (puerto 4317), que no siempre está expuesto (aprendido en el M7).
        endpoint=f"{settings.phoenix_collector_endpoint.rstrip('/')}/v1/traces",
        protocol="http/protobuf",
        project_name=settings.phoenix_project_name,
        # BatchSpanProcessor: los spans salen en segundo plano y por lotes. Con el
        # procesador simple, cada span haría un POST en el camino del request.
        batch=True,
        verbose=False,
    )
    LangChainInstrumentor().instrument(tracer_provider=proveedor)
    if settings.phoenix_instrument_anthropic_sdk:
        # ChatAnthropic usa el SDK por dentro: con los dos instrumentors cada llamada
        # queda dos veces como span LLM con tokens y Phoenix DUPLICA el costo (M7).
        from openinference.instrumentation.anthropic import AnthropicInstrumentor

        AnthropicInstrumentor().instrument(tracer_provider=proveedor)
    else:
        # El SDK de Anthropic trae instrumentación OpenTelemetry propia, encendida por
        # defecto: con un TracerProvider global también duplicaría el costo. Se lee al
        # crear cada cliente, así que se fija antes de crear los LLM. setdefault: manda el .env.
        os.environ.setdefault("ANTHROPIC_OPEN_TELEMETRY", "false")
    logger.info(
        "Trazas -> Phoenix %s (proyecto '%s')", settings.phoenix_collector_endpoint, settings.phoenix_project_name
    )
    return ObservabilityState("phoenix", True, f"proyecto '{settings.phoenix_project_name}'; {detalle}", proveedor)


def _init_langsmith(settings: Settings) -> ObservabilityState:
    # LangSmith no necesita instrumentors: LangChain envía las trazas solo cuando ve estas
    # variables. La key se lee del entorno y nunca se loguea.
    if not os.environ.get("LANGSMITH_API_KEY", "").strip():
        logger.warning("OBSERVABILITY_BACKEND=langsmith pero falta LANGSMITH_API_KEY: sin trazas.")
        return ObservabilityState("langsmith", False, "falta LANGSMITH_API_KEY")
    os.environ.setdefault("LANGSMITH_TRACING", "true")
    os.environ.setdefault("LANGSMITH_PROJECT", settings.phoenix_project_name)
    return ObservabilityState("langsmith", True, f"proyecto '{os.environ['LANGSMITH_PROJECT']}'")


# ---------------------------------------------------------------------------
# Spans propios
# ---------------------------------------------------------------------------
def tracer() -> trace.Tracer:
    """Sin backend inicializado, OpenTelemetry devuelve un tracer no-op (útil en los tests)."""
    return trace.get_tracer(TRACER_NAME)


def has_active_trace() -> bool:
    return trace.get_current_span().get_span_context().is_valid


def traced(
    name: str | None = None, *, only_with_parent: bool = False
) -> Callable[[Callable[P, Awaitable[R]]], Callable[P, Awaitable[R]]]:
    """Decorador para corrutinas: envuelve la llamada en un span.

    `start_as_current_span` registra la excepción y deja el span en ERROR si la
    función lanza. Con only_with_parent=True el span se crea solo DENTRO de una
    traza existente (p. ej. las escrituras del job store durante un run): un GET de
    polling no debe llenar Phoenix de trazas sueltas de una operación de Redis.
    """

    def decorador(funcion: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
        if not inspect.iscoroutinefunction(funcion):
            raise TypeError("traced() solo decora funciones async")
        nombre_span = name or funcion.__qualname__

        @functools.wraps(funcion)
        async def envoltura(*args: P.args, **kwargs: P.kwargs) -> R:
            if only_with_parent and not has_active_trace():
                return await funcion(*args, **kwargs)
            with tracer().start_as_current_span(nombre_span):
                return await funcion(*args, **kwargs)

        return envoltura

    return decorador


def mark_error(span: Span, exc: BaseException, message: str | None = None) -> None:
    span.record_exception(exc)
    span.set_status(Status(StatusCode.ERROR, (message or f"{type(exc).__name__}: {exc}")[:300]))


def current_trace_id() -> str | None:
    """ID (hex) de la traza activa, para guardarlo en el run y buscarlo en Phoenix."""
    contexto = trace.get_current_span().get_span_context()
    return format(contexto.trace_id, "032x") if contexto.is_valid else None


def run_attributes(thread_id: str, run_id: str, metadata: Mapping[str, Any]) -> dict[str, Any]:
    """Atributos de nuestros spans propios (OpenInference usa estas mismas claves)."""
    return {
        "session.id": thread_id,
        "run.id": run_id,
        "metadata": json.dumps(dict(metadata), ensure_ascii=False, default=str),
    }


@contextmanager
def run_context(thread_id: str, metadata: Mapping[str, Any]) -> Iterator[None]:
    """Propaga session.id y metadatos a TODOS los spans creados adentro (también a los de
    OpenInference). Usa contextvars: cada run corre en su propia tarea asyncio, así que dos
    runs en paralelo no se mezclan."""
    cm: AbstractContextManager[Any]
    try:
        from openinference.instrumentation import using_attributes
    except ImportError:  # pragma: no cover - sin openinference no hay atributos de contexto
        cm = nullcontext()
    else:
        cm = using_attributes(session_id=thread_id, metadata=dict(metadata))
    with cm:
        yield


# ---------------------------------------------------------------------------
# Uso y costo de un run (lo que devuelve GET /runs/{id})
# ---------------------------------------------------------------------------
def add_usage(acumulado: Usage, usage_metadata: Mapping[str, Any] | None, settings: Settings) -> Usage:
    """Suma el uso de un tramo (UsageMetadataCallbackHandler.usage_metadata) al acumulado.

    Un run con HITL tiene dos tramos (antes y después de la pausa): el costo es la suma.
    """
    por_modelo = {k: v.model_copy() for k, v in acumulado.by_model.items()}
    for modelo, uso in (usage_metadata or {}).items():
        previo = por_modelo.get(modelo, ModelUsage())
        entrada = previo.input_tokens + int(cast(Mapping[str, Any], uso).get("input_tokens") or 0)
        salida = previo.output_tokens + int(cast(Mapping[str, Any], uso).get("output_tokens") or 0)
        por_modelo[modelo] = ModelUsage(
            input_tokens=entrada,
            output_tokens=salida,
            cost_usd=estimate_cost_usd(modelo, entrada, salida, settings),
        )
    return Usage(
        input_tokens=sum(u.input_tokens for u in por_modelo.values()),
        output_tokens=sum(u.output_tokens for u in por_modelo.values()),
        cost_usd=round(sum(u.cost_usd or 0.0 for u in por_modelo.values()), 6),
        by_model=por_modelo,
        llm_calls=acumulado.llm_calls,
    )
