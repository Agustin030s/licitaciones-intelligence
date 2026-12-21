"""Prueba de carga: 5 runs CONCURRENTES contra la API + latencia, costo y salud del event loop.

Uso (con el stack levantado):
    python scripts/load_test.py                     # aprueba solo las pausas HITL (como una persona)
    python scripts/load_test.py --sin-aprobar       # deja los runs pausados y mide solo hasta la pausa
    python scripts/load_test.py --base-url http://localhost:8000 --timeout 900 --approval-delay 2

Lógica portada del Módulo 7, adaptada a threads/runs. Mide:
- por run: estado final, latencia de punta a punta, tiempo en espera de aprobación, tokens y costo;
- agregados: p50/p95 con y sin la espera humana, costo total y promedio por run;
- que la API NO se bloquee: mientras corren los runs consulta /health cada --health-interval
  segundos. Si el event loop se bloqueara, /health tardaría tanto como un run.
Guarda el detalle en results/load_test_<timestamp>.json y un resumen en docs/load_results.md.

Nota: el rate limit es de RATE_LIMIT_RUNS_PER_MINUTE por IP (10 por defecto): 5 runs entran.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import statistics
import sys
import time
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx

from backend.core.config import get_settings
from scripts.api_client import PREFIJO, ApiClient, Corrida, fechas_de_referencia, percentil

BASE_DIR = Path(__file__).resolve().parents[1]

# Cinco consultas distintas y realistas, cada una en su propio thread. Las de análisis de
# elegibilidad superan el umbral de costo y piden aprobación (HITL).
CONSULTAS: list[tuple[str, str | None]] = [
    ("¿Qué garantía de mantenimiento de oferta exige el Decreto 1030/2016 y en qué casos no hace falta?", None),
    ("¿Qué penalidades aplica el INPI si no se cumplen los niveles de servicio?", "pliego-inpi-2026-101-0006"),
    ("¿Cuántas licencias pide la Fuerza Aérea y cuál es el plazo de entrega?", "pliego-faa-2025-40-14-0156"),
    ("¿Nos conviene presentarnos a esta licitación? ¿Cumplimos los requisitos?", "pliego-anses-2025-63-0003"),
    (
        "Compará los criterios de evaluación de pliego-incucai-2026-67-0008 y pliego-mininterior-2025-81-0014.",
        None,
    ),
]


async def correr(
    api: ApiClient,
    i: int,
    consulta: str,
    lid: str | None,
    args: argparse.Namespace,
    as_of_date: date | None = None,
) -> dict[str, Any]:
    inicio = time.perf_counter()
    thread_id = await api.crear_thread(f"Carga {i}")
    r = await api.crear_run(thread_id, consulta, licitacion_id=lid, as_of_date=as_of_date)
    if r.status_code != 202:
        return {"consulta": consulta, "estado_final": f"HTTP_{r.status_code}", "detalle": r.text[:300]}
    corrida = Corrida(run_id=r.json()["run_id"], thread_id=thread_id)

    async def politica(pausa: dict[str, Any]) -> dict[str, Any] | None:
        if args.sin_aprobar:
            return None
        await asyncio.sleep(args.approval_delay)  # simula a la persona leyendo el pedido
        return {"approved": True, "approver": "load.test", "comment": "aprobación automática", "responsable": "qa.bot"}

    await api.seguir(corrida, politica, timeout_s=args.timeout)
    uso = corrida.run.get("usage") or {}
    total = time.perf_counter() - inicio
    return {
        "run_id": corrida.run_id,
        "thread_id": thread_id,
        "consulta": consulta,
        "licitacion_id": lid,
        "as_of_date": as_of_date.isoformat() if as_of_date else None,
        "estado_final": corrida.status,
        "latencia_total_s": round(total, 2),
        "espera_aprobacion_s": round(corrida.espera_aprobacion_s, 2),
        "latencia_sin_aprobacion_s": round(total - corrida.espera_aprobacion_s, 2),
        "pausas": [p["fase"] for p in corrida.pausas],
        "tokens": {"input": uso.get("input_tokens"), "output": uso.get("output_tokens")},
        "llm_calls": uso.get("llm_calls"),
        "costo_usd": uso.get("cost_usd"),
        "costo_estimado_previo_usd": corrida.run.get("estimated_cost_usd"),
        "intentos": corrida.run.get("attempts"),
        "trace_id": corrida.run.get("trace_id"),
        "error": corrida.run.get("error"),
        "eventos_sse": len(corrida.eventos),
    }


async def vigilar_health(http: httpx.AsyncClient, parar: asyncio.Event, intervalo: float) -> list[float | None]:
    """Latencia de /health DURANTE la carga: la prueba de que el event loop no se bloquea."""
    latencias: list[float | None] = []
    while not parar.is_set():
        t = time.perf_counter()
        try:
            await http.get(f"{PREFIJO}/health", timeout=10)
            latencias.append(round((time.perf_counter() - t) * 1000, 1))
        except httpx.HTTPError:
            latencias.append(None)  # /health no respondió
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(parar.wait(), timeout=intervalo)
    return latencias


def agregar(runs: list[dict[str, Any]], health: list[float | None]) -> dict[str, Any]:
    terminados = [r for r in runs if "latencia_total_s" in r]
    lat = [r["latencia_total_s"] for r in terminados]
    lat_sin = [r["latencia_sin_aprobacion_s"] for r in terminados]
    costos = [r["costo_usd"] for r in terminados if r.get("costo_usd") is not None]
    ok_health = [h for h in health if h is not None]
    estados: dict[str, int] = {}
    for r in runs:
        estados[r["estado_final"]] = estados.get(r["estado_final"], 0) + 1
    return {
        "latencia_p50_s": percentil(lat, 50),
        "latencia_p95_s": percentil(lat, 95),
        "latencia_sin_aprobacion_p50_s": percentil(lat_sin, 50),
        "latencia_sin_aprobacion_p95_s": percentil(lat_sin, 95),
        "costo_total_usd": round(sum(costos), 4),
        "costo_promedio_usd": round(statistics.mean(costos), 4) if costos else None,
        "estados": estados,
        "health": {
            "muestras": len(health),
            "fallidas": len(health) - len(ok_health),
            "p50_ms": percentil(ok_health, 50),
            "p95_ms": percentil(ok_health, 95),
            "max_ms": max(ok_health) if ok_health else None,
        },
    }


def imprimir(reporte: dict[str, Any]) -> None:
    print("\n" + "=" * 112)
    print(f"{'#':<3}{'estado':<20}{'total s':>9}{'espera s':>10}{'sin esp. s':>11}{'costo USD':>11}  consulta")
    for i, r in enumerate(reporte["runs"], 1):
        costo = f"{r['costo_usd']:.4f}" if r.get("costo_usd") is not None else "-"
        print(
            f"{i:<3}{r['estado_final']:<20}{r.get('latencia_total_s', '-'):>9}{r.get('espera_aprobacion_s', '-'):>10}"
            f"{r.get('latencia_sin_aprobacion_s', '-'):>11}{costo:>11}  {r['consulta'][:55]}"
        )
    a = reporte["agregados"]
    h = a["health"]
    print("-" * 112)
    print(f"Latencia p50 / p95 (con aprobación):  {a['latencia_p50_s']} s / {a['latencia_p95_s']} s")
    print(
        f"Latencia p50 / p95 (sin aprobación):  {a['latencia_sin_aprobacion_p50_s']} s / "
        f"{a['latencia_sin_aprobacion_p95_s']} s"
    )
    print(f"Costo total / promedio por run:       USD {a['costo_total_usd']} / USD {a['costo_promedio_usd']}")
    print(
        f"/health durante la carga: {h['muestras']} muestras ({h['fallidas']} fallidas), "
        f"p50 {h['p50_ms']} ms, p95 {h['p95_ms']} ms, máx {h['max_ms']} ms"
    )
    print(f"Estados: {a['estados']}")


def reporte_md(reporte: dict[str, Any]) -> str:
    a, h = reporte["agregados"], reporte["agregados"]["health"]
    lineas = [
        "# Resultados de la prueba de carga",
        "",
        f"Generado por `scripts/load_test.py` el {reporte['inicio_local']}: **{len(reporte['runs'])} runs "
        f"concurrentes**, {reporte['workers_nota']}. Phoenix: proyecto `{reporte['proyecto']}`, "
        f"entre {reporte['inicio_local']} y {reporte['fin_local']}.",
        "",
        "| Métrica | Valor |",
        "|---|---|",
        f"| Latencia p50 / p95 (de punta a punta, con la espera de aprobación) | {a['latencia_p50_s']} s / "
        f"{a['latencia_p95_s']} s |",
        f"| Latencia p50 / p95 (sin la espera humana) | {a['latencia_sin_aprobacion_p50_s']} s / "
        f"{a['latencia_sin_aprobacion_p95_s']} s |",
        f"| Costo total / promedio por run | USD {a['costo_total_usd']} / USD {a['costo_promedio_usd']} |",
        f"| `/health` durante la carga (p50 / p95 / máx) | {h['p50_ms']} / {h['p95_ms']} / {h['max_ms']} ms "
        f"({h['muestras']} muestras, {h['fallidas']} fallidas) |",
        f"| Estados finales | {a['estados']} |",
        "",
        "| # | Estado | Total (s) | Espera HITL (s) | Sin espera (s) | Costo (USD) | Pausas | Consulta |",
        "|---|---|---:|---:|---:|---:|---|---|",
    ]
    for i, r in enumerate(reporte["runs"], 1):
        costo = f"{r['costo_usd']:.4f}" if r.get("costo_usd") is not None else "-"
        lineas.append(
            f"| {i} | {r['estado_final']} | {r.get('latencia_total_s', '-')} | {r.get('espera_aprobacion_s', '-')} | "
            f"{r.get('latencia_sin_aprobacion_s', '-')} | {costo} | {', '.join(r.get('pausas') or []) or '-'} | "
            f"{r['consulta'][:70]} |"
        )
    lineas += [
        "",
        "**Cómo leerlo:** si el event loop se bloqueara (una llamada síncrona dentro de un `async def`), "
        "`/health` tardaría lo mismo que un run. Con decenas de milisegundos mientras corren 5 runs, la API "
        "sigue atendiendo: los runs los ejecutan los workers y todo el I/O es asíncrono.",
        "",
    ]
    return "\n".join(lineas)


async def main(args: argparse.Namespace) -> int:
    settings = get_settings()
    clave = settings.approval_api_key.get_secret_value() if settings.approval_api_key else None
    if not clave and not args.sin_aprobar:
        print("Falta APPROVAL_API_KEY en el .env (o usá --sin-aprobar).")
        return 2
    async with ApiClient(args.base_url, approval_key=clave) as api:
        try:
            salud = await api.health()
        except httpx.HTTPError as exc:
            print(f"La API no responde en {args.base_url} ({type(exc).__name__}). ¿Levantaste el stack?")
            return 2
        workers = salud.get("components", {}).get("workers", {}).get("detail", "workers: ?")
        print(f"API {salud.get('status')} · {workers}")
        inicio = datetime.now(UTC)
        parar = asyncio.Event()
        vigia = asyncio.create_task(vigilar_health(api.http, parar, args.health_interval))
        # Fecha de referencia = apertura − 7 días (ADR 0010): las licitaciones ya cerraron.
        referencias = await fechas_de_referencia(7)
        runs = await asyncio.gather(
            *(
                correr(api, i, c, lid, args, referencias.get(lid) if lid else None)
                for i, (c, lid) in enumerate(CONSULTAS, 1)
            )
        )
        parar.set()
        health = await vigia
        fin = datetime.now(UTC)

    fmt = "%Y-%m-%d %H:%M:%S %z"
    reporte = {
        "inicio_utc": inicio.isoformat(),
        "fin_utc": fin.isoformat(),
        "inicio_local": inicio.astimezone().strftime(fmt),
        "fin_local": fin.astimezone().strftime(fmt),
        "proyecto": settings.phoenix_project_name,
        "workers_nota": workers,
        "runs": list(runs),
        "health_ms": health,
        "agregados": agregar(list(runs), health),
    }
    imprimir(reporte)
    resultados = BASE_DIR / "results"
    resultados.mkdir(exist_ok=True)
    crudo = resultados / f"load_test_{inicio.strftime('%Y%m%dT%H%M%S')}.json"
    crudo.write_text(json.dumps(reporte, ensure_ascii=False, indent=2), encoding="utf-8")
    md = BASE_DIR / "docs" / "load_results.md"
    md.write_text(reporte_md(reporte), encoding="utf-8")
    print(f"Detalle en {crudo} · resumen en {md}")
    ok = all(r["estado_final"] in {"DONE", "REJECTED", "AWAITING_APPROVAL"} for r in runs)
    return 0 if ok else 1


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Prueba de carga: 5 runs concurrentes.")
    p.add_argument("--base-url", default="http://localhost:8000")
    p.add_argument("--sin-aprobar", action="store_true", help="No aprueba: los runs con HITL quedan en pausa.")
    p.add_argument("--approval-delay", type=float, default=1.0, help="Segundos que 'tarda' la persona en aprobar.")
    p.add_argument("--health-interval", type=float, default=0.5)
    p.add_argument("--timeout", type=float, default=900, help="Timeout por run, en segundos.")
    return p.parse_args()


if __name__ == "__main__":
    sys.exit(asyncio.run(main(parse_args())))
