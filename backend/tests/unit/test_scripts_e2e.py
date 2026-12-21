"""Los scripts de smoke y carga contra la API en memoria (LLMs simulados): verifica el CLIENTE
(polling, aprobaciones, relectura del SSE, chequeos y reportes) antes de gastar en la corrida real."""

from __future__ import annotations

import argparse
from collections.abc import AsyncIterator, Callable
from datetime import date
from pathlib import Path

import httpx
import pytest

from backend.app.main import create_app
from backend.core.config import Settings
from backend.tests.agent_fakes import LID
from backend.tests.runtime_fakes import APPROVAL_KEY, fake_runtime_factory, service_settings
from scripts import load_test, smoke_test
from scripts.api_client import ApiClient, Corrida, aprobar_todo, percentil


@pytest.fixture
async def api(make_settings: Callable[..., Settings]) -> AsyncIterator[ApiClient]:
    s = service_settings(make_settings, worker_concurrency=2, enable_fault_injection=True)
    app = create_app(s, runtime_factory=fake_runtime_factory())
    async with app.router.lifespan_context(app):
        transporte = httpx.ASGITransport(app=app)
        async with ApiClient("http://test", approval_key=APPROVAL_KEY, transport=transporte) as cliente:
            yield cliente


# Las fakes tienen la apertura el 2027-03-15: una semana antes, el proceso está abierto.
REFERENCIAS = {LID: date(2027, 3, 8)}


def _args(**extra: object) -> argparse.Namespace:
    base = {"licitacion": LID, "hitl_licitacion": LID, "comparar": (LID, "otra"), "timeout": 30}
    return argparse.Namespace(**{**base, **extra})


async def test_caso_hitl_aprobado(api: ApiClient) -> None:
    caso = next(c for c in smoke_test.armar_casos(_args(), REFERENCIAS) if c.numero == 4)
    resultado = await smoke_test.correr_caso(api, caso, timeout_s=30)
    assert resultado.ok, [ch for ch in resultado.chequeos if not ch.ok]
    assert resultado.corrida and [p["fase"] for p in resultado.corrida.pausas] == ["accion"]


async def test_caso_elegibilidad_rechaza_el_registro(api: ApiClient) -> None:
    caso = next(c for c in smoke_test.armar_casos(_args(), REFERENCIAS) if c.numero == 1)
    resultado = await smoke_test.correr_caso(api, caso, timeout_s=30)
    assert resultado.corrida and resultado.corrida.status == "REJECTED"
    fallidos = {ch.nombre for ch in resultado.chequeos if not ch.ok}
    # Los fakes no simulan los cálculos ni puntajes reales: solo esos chequeos pueden fallar acá.
    assert fallidos <= {"cálculos deterministas (si hay datos)", "participó eligibility_agent"}


def test_calculos_solo_si_hay_datos() -> None:
    sin_datos = {"requirements": {"plazos": {}}, "calculations": []}
    assert smoke_test.calculos_si_hay_datos(sin_datos).ok
    con_monto = {
        "requirements": {"monto_estimado_ars": 1e6, "garantia_oferta_pct": 5, "plazos": {}},
        "calculations": [],
    }
    assert not smoke_test.calculos_si_hay_datos(con_monto).ok
    assert smoke_test.calculos_si_hay_datos({**con_monto, "calculations": [{"nombre": "garantia"}]}).ok


async def test_caso_falla_forzada(api: ApiClient) -> None:
    caso = next(c for c in smoke_test.armar_casos(_args(), REFERENCIAS) if c.numero == 6)
    resultado = await smoke_test.correr_caso(api, caso, timeout_s=30)
    nombres = {ch.nombre: ch.ok for ch in resultado.chequeos}
    assert nombres["estado ∈ {FAILED}"] and nombres["error.type = vector_store_error"]
    assert nombres["SSE: cierra con run.failed"]


async def test_reporte_markdown(api: ApiClient, tmp_path: Path) -> None:
    casos = [c for c in smoke_test.armar_casos(_args(), REFERENCIAS) if c.numero in (4, 6)]
    resultados = [await smoke_test.correr_caso(api, c, timeout_s=30) for c in casos]
    meta = dict.fromkeys(("proyecto", "phoenix_url", "inicio_utc", "fin_utc", "inicio_local", "fin_local"), "x")
    md = smoke_test.reporte_md(resultados, meta)
    assert "| 4 | HITL aprobado | ✅ | DONE" in md and "Falla forzada" in md
    smoke_test.imprimir(resultados)


async def test_carga_concurrente_y_health(api: ApiClient) -> None:
    args = argparse.Namespace(sin_aprobar=False, approval_delay=0, timeout=30)
    runs = [await load_test.correr(api, 1, "¿Nos conviene?", LID, args, date(2027, 3, 8))]
    agregados = load_test.agregar(runs, [5.0, None, 7.0])
    assert runs[0]["estado_final"] == "DONE" and runs[0]["pausas"] == ["accion"]
    assert agregados["health"]["fallidas"] == 1 and agregados["estados"] == {"DONE": 1}
    reporte = {
        "runs": runs,
        "agregados": agregados,
        "inicio_local": "x",
        "fin_local": "y",
        "proyecto": "p",
        "workers_nota": "2 workers",
    }
    assert "Latencia p50 / p95" in load_test.reporte_md(reporte)
    load_test.imprimir(reporte)


async def test_sin_aprobar_queda_en_pausa(api: ApiClient) -> None:
    thread = await api.crear_thread()
    r = await api.crear_run(thread, "¿Nos conviene?", licitacion_id=LID)

    async def nunca(pausa: dict[str, object]) -> None:
        return None

    corrida = await api.seguir(Corrida(r.json()["run_id"], thread), nunca, timeout_s=30)
    assert corrida.status == "AWAITING_APPROVAL" and corrida.eventos == []
    assert (await aprobar_todo({}))["approved"]


def test_percentil() -> None:
    assert percentil([], 50) is None
    assert percentil([1.0, 2.0, 3.0, 4.0], 50) == 2.5 and percentil([5.0], 95) == 5.0


async def test_caso_retrospectivo_sin_fecha_de_referencia(api: ApiClient) -> None:
    """Sin as_of_date la fake usa HOY=2027-02-01 (abierto); con el reloj después de la apertura,
    el caso 7 exige el aviso de análisis retrospectivo."""
    caso = next(c for c in smoke_test.armar_casos(_args(), REFERENCIAS) if c.numero == 7)
    resultado = await smoke_test.correr_caso(api, caso, timeout_s=30)
    fallidos = {ch.nombre for ch in resultado.chequeos if not ch.ok}
    assert "sin fecha de referencia: usa hoy" not in fallidos
    assert "informe marcado proceso_cerrado" in fallidos  # con HOY=2027-02-01 el proceso sigue abierto
