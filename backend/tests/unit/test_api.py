"""API HTTP de punta a punta (httpx + ASGI, con el lifespan real): 202, 404, 409, 401, 422,
429, problem+json, X-Request-ID, SSE con Last-Event-ID, HITL y documentos.

El runtime usa fakeredis, LLMs simulados y el corpus de prueba: sin Redis ni keys reales.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from backend.app.main import create_app
from backend.core.config import Settings
from backend.tests.agent_fakes import LID, NORMA_DOC, RESPUESTA_OK
from backend.tests.runtime_fakes import APPROVAL_KEY, fake_runtime_factory, service_settings

P = "/api/v1"
PREGUNTA = {"message": "¿Nos conviene presentarnos a esta licitación?", "licitacion_id": LID}
PROBLEM = "application/problem+json"


async def _cliente(settings: Settings) -> AsyncIterator[tuple[httpx.AsyncClient, FastAPI]]:
    app = create_app(settings, runtime_factory=fake_runtime_factory())
    async with app.router.lifespan_context(app):
        transporte = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transporte, base_url="http://test") as cliente:
            yield cliente, app


@pytest.fixture
def s(make_settings: Callable[..., Settings]) -> Settings:
    return service_settings(make_settings, worker_concurrency=1)


@pytest.fixture
async def api(s: Settings) -> AsyncIterator[httpx.AsyncClient]:
    async for cliente, _ in _cliente(s):
        yield cliente


async def _thread(api: httpx.AsyncClient) -> str:
    r = await api.post(f"{P}/threads", json={"title": "Prueba"})
    assert r.status_code == 201
    return str(r.json()["thread_id"])


async def _esperar(api: httpx.AsyncClient, run_id: str, *estados: str, intentos: int = 200) -> dict[str, Any]:
    for _ in range(intentos):
        cuerpo: dict[str, Any] = (await api.get(f"{P}/runs/{run_id}")).json()
        if cuerpo["status"] in estados:
            return cuerpo
        await asyncio.sleep(0.05)
    raise AssertionError(f"El run {run_id} no llegó a {estados}: {cuerpo['status']}")


def _eventos_sse(texto: str) -> list[dict[str, Any]]:
    eventos, actual = [], {}
    for linea in texto.splitlines():
        if not linea:
            if actual:
                eventos.append(actual)
            actual = {}
        elif linea.startswith(":"):
            actual.setdefault("comment", linea[1:].strip())
        else:
            clave, _, valor = linea.partition(": ")
            actual[clave] = json.loads(valor) if clave == "data" else valor
    if actual:
        eventos.append(actual)
    return eventos


# --- threads ---------------------------------------------------------------------
async def test_threads(api: httpx.AsyncClient) -> None:
    thread_id = await _thread(api)
    assert (await api.post(f"{P}/threads")).status_code == 201  # el body es opcional
    lista = (await api.get(f"{P}/threads", params={"limit": 1})).json()
    assert lista["total"] == 2 and len(lista["items"]) == 1
    historial = (await api.get(f"{P}/threads/{thread_id}")).json()
    assert historial["thread"]["title"] == "Prueba" and historial["messages"] == []
    r = await api.get(f"{P}/threads/thr_no_existe")
    assert r.status_code == 404 and r.headers["content-type"] == PROBLEM
    problema = r.json()
    assert problema["code"] == "not_found" and problema["request_id"] == r.headers["x-request-id"]
    assert "Traceback" not in r.text


# --- runs: 202, idempotencia, 409, 422 --------------------------------------------------
async def test_crear_run_responde_202_y_es_idempotente(api: httpx.AsyncClient) -> None:
    thread_id = await _thread(api)
    headers = {"Idempotency-Key": "pedido-0001-abcd", "X-Request-ID": "req-test-123"}
    r = await api.post(f"{P}/threads/{thread_id}/runs", json=PREGUNTA, headers=headers)
    assert r.status_code == 202 and r.headers["x-request-id"] == "req-test-123"
    cuerpo = r.json()
    assert cuerpo["status"] == "PENDING" and not cuerpo["idempotent_replay"]
    assert r.headers["location"] == cuerpo["links"]["self"] == f"{P}/runs/{cuerpo['run_id']}"
    repetido = await api.post(f"{P}/threads/{thread_id}/runs", json=PREGUNTA, headers=headers)
    assert repetido.status_code == 202 and repetido.json()["run_id"] == cuerpo["run_id"]
    assert repetido.json()["idempotent_replay"]
    otro = await api.post(f"{P}/threads/{thread_id}/runs", json=PREGUNTA)
    assert otro.status_code == 409 and otro.json()["code"] == "conflict"  # ya hay un run activo
    run = await _esperar(api, cuerpo["run_id"], "AWAITING_APPROVAL")
    assert run["request_id"] == "req-test-123"  # el id de correlación viaja al run (y a la traza)


async def test_validaciones_422(api: httpx.AsyncClient) -> None:
    thread_id = await _thread(api)
    r = await api.post(f"{P}/threads/{thread_id}/runs", json={"message": "  "})
    assert r.status_code == 422 and r.headers["content-type"] == PROBLEM
    assert r.json()["code"] == "validation_error" and r.json()["errors"]
    r = await api.post(f"{P}/threads/{thread_id}/runs", json={**PREGUNTA, "licitacion_id": "NO VALIDO"})
    assert r.status_code == 422
    r = await api.post(f"{P}/threads/{thread_id}/runs", json=PREGUNTA, headers={"Idempotency-Key": "x"})
    assert r.status_code == 422  # key demasiado corta
    r = await api.post(f"{P}/threads/{thread_id}/runs", json={**PREGUNTA, "licitacion_id": "pliego-otro-2026"})
    assert r.status_code == 404 and "no está indexada" in r.json()["detail"]
    assert (await api.post(f"{P}/threads/thr_x/runs", json=PREGUNTA)).status_code == 404
    assert (await api.get(f"{P}/runs/run_x")).status_code == 404


# --- HITL ------------------------------------------------------------------------------
async def test_aprobacion_protegida_y_flujo_completo(api: httpx.AsyncClient) -> None:
    thread_id = await _thread(api)
    run_id = (await api.post(f"{P}/threads/{thread_id}/runs", json=PREGUNTA)).json()["run_id"]
    url = f"{P}/runs/{run_id}/approval"
    decision = {"approved": True, "approver": "ana.perez", "responsable": "juan.diaz"}

    r = await api.post(url, json=decision)
    assert r.status_code == 401 and r.json()["code"] == "unauthorized"
    assert (await api.post(url, json=decision, headers={"X-Approval-Key": "mala"})).status_code == 401
    clave = {"X-Approval-Key": APPROVAL_KEY}

    pausado = await _esperar(api, run_id, "AWAITING_APPROVAL")
    assert pausado["pending_action"]["fase"] == "accion" and pausado["estimated_cost_usd"]
    assert (await api.post(url, json={"approved": True, "approver": " "}, headers=clave)).status_code == 422

    r = await api.post(url, json=decision, headers=clave)
    assert r.status_code == 200 and r.json()["status"] == "PENDING"
    assert r.json()["approvals"][0]["responsable"] == "juan.diaz"
    final = await _esperar(api, run_id, "DONE")
    assert final["final_answer"] == RESPUESTA_OK and final["result"]["executed_action"]["responsable"] == "juan.diaz"
    assert final["usage"]["llm_calls"] > 0 and "fault" not in final

    r = await api.post(url, json=decision, headers=clave)
    assert r.status_code == 409 and "no está esperando aprobación" in r.json()["detail"]

    historial = (await api.get(f"{P}/threads/{thread_id}")).json()
    assert [m["role"] for m in historial["messages"]] == ["user", "assistant"]
    assert historial["thread"]["last_status"] == "DONE"
    runs = (await api.get(f"{P}/threads/{thread_id}/runs")).json()
    assert runs["total"] == 1 and runs["items"][0]["run_id"] == run_id


async def test_cancelar(api: httpx.AsyncClient) -> None:
    thread_id = await _thread(api)
    run_id = (await api.post(f"{P}/threads/{thread_id}/runs", json=PREGUNTA)).json()["run_id"]
    await _esperar(api, run_id, "AWAITING_APPROVAL")
    r = await api.post(f"{P}/runs/{run_id}/cancel")
    assert r.status_code == 200 and r.json()["status"] == "CANCELLED"
    assert (await api.post(f"{P}/runs/{run_id}/cancel")).status_code == 409
    # El thread queda libre: se puede seguir conversando (la pausa vieja se descarta).
    nuevo = await api.post(f"{P}/threads/{thread_id}/runs", json={"message": "¿Qué garantía fija la normativa?"})
    assert nuevo.status_code == 202


# --- SSE --------------------------------------------------------------------------------
async def test_sse_con_last_event_id(api: httpx.AsyncClient) -> None:
    thread_id = await _thread(api)
    run_id = (await api.post(f"{P}/threads/{thread_id}/runs", json=PREGUNTA)).json()["run_id"]
    await _esperar(api, run_id, "AWAITING_APPROVAL")
    await api.post(
        f"{P}/runs/{run_id}/approval",
        json={"approved": False, "approver": "ana"},
        headers={"X-Approval-Key": APPROVAL_KEY},
    )
    await _esperar(api, run_id, "REJECTED")

    r = await api.get(f"{P}/runs/{run_id}/stream")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    eventos = [e for e in _eventos_sse(r.text) if "event" in e]
    tipos = [e["event"] for e in eventos]
    assert tipos[0] == "run.started" and "hitl.required" in tipos and tipos[-1] == "run.completed"
    assert {"agent.started", "tool.called", "token", "citation"} <= set(tipos)
    assert all(e["data"]["type"] == e["event"] and e["data"]["run_id"] == run_id for e in eventos)
    assert eventos[-1]["data"]["status"] == "REJECTED"

    # Reconexión: con Last-Event-ID llega SOLO lo posterior, sin repetir nada.
    corte = tipos.index("hitl.required")
    r2 = await api.get(f"{P}/runs/{run_id}/stream", headers={"Last-Event-ID": eventos[corte]["id"]})
    resto = [e for e in _eventos_sse(r2.text) if "event" in e]
    assert [e["id"] for e in resto] == [e["id"] for e in eventos[corte + 1 :]]

    assert (await api.get(f"{P}/runs/{run_id}/stream", headers={"Last-Event-ID": "abc"})).status_code == 400
    assert (await api.get(f"{P}/runs/run_x/stream")).status_code == 404


async def test_sse_de_un_run_fallido_cierra_con_run_failed(make_settings: Callable[..., Settings]) -> None:
    s = service_settings(make_settings, worker_concurrency=1, enable_fault_injection=True)
    async for api, _ in _cliente(s):
        thread_id = await _thread(api)
        r = await api.post(
            f"{P}/threads/{thread_id}/runs", json=PREGUNTA, headers={"X-Fault-Injection": "vector_store"}
        )
        run = await _esperar(api, r.json()["run_id"], "FAILED")
        assert run["error"]["type"] == "vector_store_error"
        eventos = [e for e in _eventos_sse((await api.get(f"{P}/runs/{run['run_id']}/stream")).text) if "event" in e]
        assert eventos[-1]["event"] == "run.failed" and eventos[-1]["data"]["error"]["type"] == "vector_store_error"


async def test_falla_inyectada_deshabilitada_por_defecto(api: httpx.AsyncClient) -> None:
    thread_id = await _thread(api)
    r = await api.post(f"{P}/threads/{thread_id}/runs", json=PREGUNTA, headers={"X-Fault-Injection": "vector_store"})
    assert r.status_code == 400 and r.json()["code"] == "bad_request"


# --- rate limit -----------------------------------------------------------------------------
async def test_rate_limit_por_ip(make_settings: Callable[..., Settings]) -> None:
    async for api, _ in _cliente(service_settings(make_settings, rate_limit_runs_per_minute=1)):
        thread_id = await _thread(api)
        assert (await api.post(f"{P}/threads/{thread_id}/runs", json=PREGUNTA)).status_code == 202
        r = await api.post(f"{P}/threads/{thread_id}/runs", json=PREGUNTA)
        assert r.status_code == 429 and r.json()["code"] == "rate_limited" and int(r.headers["retry-after"]) > 0


# --- documentos -------------------------------------------------------------------------------
async def test_documentos_y_visor(api: httpx.AsyncClient) -> None:
    docs = (await api.get(f"{P}/documents")).json()
    assert {d["doc_id"] for d in docs["items"]} == {LID, NORMA_DOC} and docs["total"] == 2
    assert not any(d["has_pdf"] for d in docs["items"])  # los PDF de prueba no existen en data/raw
    pagina = (await api.get(f"{P}/documents/{LID}/pages/3", params={"highlight": "cinco por ciento"})).json()
    assert "garantía" in pagina["text"] and pagina["highlight"] == "cinco por ciento" and pagina["pdf_url"] is None
    sin_resaltar = (await api.get(f"{P}/documents/{LID}/pages/3", params={"highlight": "no aparece"})).json()
    assert sin_resaltar["highlight"] is None
    assert (await api.get(f"{P}/documents/{LID}/pages/99")).status_code == 404
    assert (await api.get(f"{P}/documents/no-existe-0/pages/1")).status_code == 404
    assert (await api.get(f"{P}/documents/{LID}/pdf")).status_code == 404
    assert (await api.get(f"{P}/documents/../etc/pages/1")).status_code in (404, 422)


# --- health, ready, OpenAPI y errores ---------------------------------------------------------
async def test_health_y_ready(api: httpx.AsyncClient) -> None:
    salud = (await api.get(f"{P}/health")).json()
    c = salud["components"]
    assert c["redis"]["status"] == "up" and c["llm"]["status"] == "up" and c["workers"]["status"] == "up"
    # fakeredis no tiene RediSearch: con CHECKPOINTER=memory es "degraded", no "down".
    assert c["redis_modules"]["status"] == "degraded" and "RediSearch" in c["redis_modules"]["detail"]
    assert c["phoenix"]["status"] == "disabled" and salud["status"] == "degraded"
    listo = await api.get(f"{P}/ready")
    assert listo.status_code == 200 and listo.json() == {"ready": True, "missing": []}


async def test_ready_503_si_faltan_modulos_con_checkpointer_redis(make_settings: Callable[..., Settings]) -> None:
    from backend.services.health import check_all, missing_for_ready, overall

    async for _, app in _cliente(service_settings(make_settings)):
        rt = app.state.runtime
        rt.settings = rt.settings.model_copy(update={"checkpointer": "redis"})
        componentes = await check_all(rt, workers_alive=None)
        assert missing_for_ready(componentes) == ["redis_modules"] and overall(componentes) == "down"


async def test_openapi_y_errores_genericos(api: httpx.AsyncClient) -> None:
    esquema = (await api.get("/openapi.json")).json()
    assert f"{P}/threads/{{thread_id}}/runs" in esquema["paths"]
    assert "Idempotency-Key" in json.dumps(esquema["paths"][f"{P}/threads/{{thread_id}}/runs"])
    r = await api.get(f"{P}/no-existe")
    assert r.status_code == 404 and r.headers["content-type"] == PROBLEM and r.headers["x-request-id"]
    assert (await api.delete(f"{P}/threads")).status_code == 405
    r = await api.get(f"{P}/threads", headers={"X-Request-ID": "invalido con espacios; DROP"})
    assert r.headers["x-request-id"] != "invalido con espacios; DROP"  # se reemplaza por uno propio


async def test_error_inesperado_sin_traceback(api: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from backend.services.run_service import RunService

    async def roto(self: Any, **kwargs: Any) -> Any:
        raise RuntimeError("secreto interno sk-ant-api03-XXXXXXXXXXXX")

    monkeypatch.setattr(RunService, "list_threads", roto)
    r = await api.get(f"{P}/threads")
    assert r.status_code == 500 and r.json()["code"] == "internal_error"
    assert "secreto" not in r.text and "Traceback" not in r.text


async def test_as_of_date_viaja_al_run(api: httpx.AsyncClient) -> None:
    thread_id = await _thread(api)
    r = await api.post(f"{P}/threads/{thread_id}/runs", json={**PREGUNTA, "as_of_date": "2027-03-08"})
    assert r.status_code == 202
    run = await _esperar(api, r.json()["run_id"], "AWAITING_APPROVAL")
    assert run["as_of_date"] == "2027-03-08"
    otro = await _thread(api)
    invalido = await api.post(f"{P}/threads/{otro}/runs", json={**PREGUNTA, "as_of_date": "08/03/2027"})
    assert invalido.status_code == 422
