"""Observabilidad (nunca tumba el servicio), arranque del runtime y persistencia tras un reinicio."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any

import fakeredis
import httpx
import pytest

from backend.app.main import create_app
from backend.core.config import Settings
from backend.core.errors import ConfigError, StorageError, VectorStoreError
from backend.core.observability import add_usage, has_active_trace, init_observability, traced
from backend.domain.runs import Usage
from backend.services.runtime import GuardedSearch, _crear_llms, fault_var, open_runtime
from backend.tests.agent_fakes import LID
from backend.tests.runtime_fakes import APPROVAL_KEY, fake_runtime_factory, service_settings

P = "/api/v1"


# --- observabilidad ---------------------------------------------------------------------
async def test_sin_backend_no_hace_nada(settings: Settings) -> None:
    estado = await init_observability(settings)
    assert not estado.active and "desactivada" in estado.detail
    estado.shutdown()  # sin proveedor: no falla


async def test_phoenix_caido_no_tumba_el_arranque(make_settings: Callable[..., Settings], monkeypatch: Any) -> None:
    import phoenix.otel

    def explota(**kwargs: Any) -> Any:
        raise RuntimeError("no se pudo registrar")

    monkeypatch.setattr(phoenix.otel, "register", explota)
    s = make_settings(observability_backend="phoenix", phoenix_collector_endpoint="http://127.0.0.1:9")
    estado = await init_observability(s)
    assert not estado.active and "RuntimeError" in estado.detail


async def test_langsmith_sin_key(make_settings: Callable[..., Settings], monkeypatch: Any) -> None:
    monkeypatch.delenv("LANGSMITH_API_KEY", raising=False)
    estado = await init_observability(make_settings(observability_backend="langsmith"))
    assert not estado.active and "LANGSMITH_API_KEY" in estado.detail


async def test_traced_solo_con_padre_no_crea_trazas_sueltas() -> None:
    vistos: list[bool] = []

    @traced("prueba", only_with_parent=True)
    async def operacion() -> int:
        vistos.append(has_active_trace())
        return 1

    assert await operacion() == 1 and vistos == [False]
    with pytest.raises(TypeError):
        traced()(lambda: None)  # type: ignore[arg-type]


def test_uso_acumulado_por_tramos(settings: Settings) -> None:
    tramo = {"claude-sonnet-5-5": {"input_tokens": 1_000_000, "output_tokens": 100_000}}
    uno = add_usage(Usage(), tramo, settings)
    dos = add_usage(uno, {"claude-haiku-5-5-20261101": {"input_tokens": 1_000_000, "output_tokens": 0}}, settings)
    assert uno.cost_usd == pytest.approx(3.0)
    assert dos.cost_usd == pytest.approx(3.1) and dos.input_tokens == 2_000_000  # ID con sufijo de versión
    assert add_usage(dos, {"modelo-sin-precio": {"input_tokens": 5}}, settings).cost_usd == pytest.approx(3.1)


# --- runtime --------------------------------------------------------------------------------
async def test_redis_inaccesible_da_un_error_claro(make_settings: Callable[..., Settings]) -> None:
    s = make_settings(redis_url="redis://127.0.0.1:1/0", redis_socket_timeout_s=0.5, redis_block_timeout_s=0.1)
    with pytest.raises(StorageError, match="docker compose up -d redis"):
        async with open_runtime(s):
            pass


def test_sin_api_key_el_runtime_arranca_igual(settings: Settings) -> None:
    llms, error = _crear_llms(settings)
    assert isinstance(error, ConfigError) and llms.supervisor is None


async def test_busqueda_abre_el_vector_store_una_vez_y_aplica_la_falla(settings: Settings) -> None:
    class Store:
        aperturas = 0

        async def ensure(self, **kwargs: Any) -> None:
            Store.aperturas += 1

    class Buscador:
        async def search(self, query: str, **kwargs: Any) -> list[Any]:
            return []

    busqueda = GuardedSearch(Buscador(), Store(), settings)  # type: ignore[arg-type]
    await asyncio.gather(busqueda.search("a"), busqueda.search("b"))
    assert Store.aperturas == 1
    token = fault_var.set("vector_store")
    try:
        with pytest.raises(VectorStoreError, match="falla inyectada"):
            await busqueda.search("c")
    finally:
        fault_var.reset(token)


# --- persistencia: la conversación sobrevive a un reinicio de la API ------------------------------
async def test_conversacion_y_run_pausado_sobreviven_a_un_reinicio(
    make_settings: Callable[..., Settings], tmp_path: Path
) -> None:
    s = service_settings(
        make_settings, worker_concurrency=1, checkpointer="sqlite", sqlite_checkpoint_path=tmp_path / "c.sqlite"
    )
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)  # el "Redis" que sobrevive al reinicio

    async def esperar(api: httpx.AsyncClient, run_id: str, estado: str) -> dict[str, Any]:
        for _ in range(200):
            cuerpo: dict[str, Any] = (await api.get(f"{P}/runs/{run_id}")).json()
            if cuerpo["status"] == estado:
                return cuerpo
            await asyncio.sleep(0.05)
        raise AssertionError(cuerpo["status"])

    async def levantar() -> Any:
        app = create_app(s, runtime_factory=fake_runtime_factory(redis=redis))
        return app, httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")

    # 1) Primer proceso: pregunta y queda pausado esperando aprobación.
    app, api = await levantar()
    async with app.router.lifespan_context(app), api:
        thread_id = (await api.post(f"{P}/threads")).json()["thread_id"]
        run_id = (
            await api.post(f"{P}/threads/{thread_id}/runs", json={"message": "¿Nos conviene?", "licitacion_id": LID})
        ).json()["run_id"]
        await esperar(api, run_id, "AWAITING_APPROVAL")

    # 2) "Reinicio": app, runtime, grafo y conexión a SQLite nuevos; el estado sale del disco.
    app, api = await levantar()
    async with app.router.lifespan_context(app), api:
        historial = (await api.get(f"{P}/threads/{thread_id}")).json()
        # La respuesta ya estaba escrita: lo pausado es REGISTRAR la oportunidad en el CRM.
        assert [m["role"] for m in historial["messages"]] == ["user", "assistant"]
        assert (await api.get(f"{P}/runs/{run_id}")).json()["status"] == "AWAITING_APPROVAL"
        r = await api.post(
            f"{P}/runs/{run_id}/approval",
            json={"approved": True, "approver": "ana.perez"},
            headers={"X-Approval-Key": APPROVAL_KEY},
        )
        assert r.status_code == 200
        final = await esperar(api, run_id, "DONE")
        assert final["result"]["executed_action"]["licitacion_id"] == LID
        historial = (await api.get(f"{P}/threads/{thread_id}")).json()
        assert [m["role"] for m in historial["messages"]] == ["user", "assistant"]


async def test_health_abre_el_vector_store_aunque_nadie_haya_buscado(make_settings: Callable[..., Settings]) -> None:
    """Regresión del smoke test: con los runs en el worker, la API nunca buscaba y /health
    marcaba el vector store "down" (no inicializado) aunque estuviera bien."""
    from backend.services.health import check_all

    class Store:
        def __init__(self, existe: bool) -> None:
            self.existe, self.abierto = existe, False

        async def ensure(self, **kwargs: Any) -> None:
            if not self.existe:
                raise ConfigError("La colección no existe: corré la ingesta.")
            self.abierto = True

        async def healthcheck(self) -> tuple[bool, str]:
            return (True, "120 chunks") if self.abierto else (False, "ConfigError: no inicializado")

    app = create_app(service_settings(make_settings), runtime_factory=fake_runtime_factory())
    async with app.router.lifespan_context(app):
        rt = app.state.runtime
        for existe, esperado in ((False, "down"), (True, "up")):
            rt.vector_store = Store(existe)
            rt.search_guard = GuardedSearch(rt.search_guard.buscador, rt.vector_store, rt.settings)
            componente = (await check_all(rt, workers_alive=None))["vector_store"]
            assert componente.status == esperado, componente.detail
        assert "ingesta" not in componente.detail
