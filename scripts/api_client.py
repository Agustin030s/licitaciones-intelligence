"""Cliente HTTP mínimo de la API, compartido por smoke_test.py y load_test.py.

Habla SOLO por HTTP (como el frontend): no importa nada del backend salvo la configuración,
para leer APPROVAL_API_KEY del .env. Así las pruebas ejercitan exactamente lo que se despliega.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

import httpx

TERMINALES = {"DONE", "FAILED", "REJECTED", "CANCELLED"}
PREFIJO = "/api/v1"

# Política de aprobación: recibe el pending_action del run pausado y devuelve el body de
# POST /approval (approved, approver, comment, responsable) o None para dejarlo en pausa.
Politica = Callable[[dict[str, Any]], Awaitable[dict[str, Any] | None]]


async def aprobar_todo(pausa: dict[str, Any]) -> dict[str, Any]:
    return {"approved": True, "approver": "smoke.test", "comment": "aprobación automática", "responsable": "qa.bot"}


@dataclass
class Corrida:
    """Lo que se observó de un run, desde el cliente."""

    run_id: str
    thread_id: str
    status: str = "PENDING"
    latencia_s: float = 0.0
    espera_aprobacion_s: float = 0.0
    pausas: list[dict[str, Any]] = field(default_factory=list)
    run: dict[str, Any] = field(default_factory=dict)
    eventos: list[dict[str, Any]] = field(default_factory=list)

    @property
    def costo_usd(self) -> float:
        return float((self.run.get("usage") or {}).get("cost_usd") or 0.0)

    @property
    def tipos_de_evento(self) -> list[str]:
        return [e["type"] for e in self.eventos]


class ApiClient:
    def __init__(
        self,
        base_url: str,
        *,
        approval_key: str | None,
        timeout_s: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,  # los tests pasan un ASGITransport
    ) -> None:
        self.http = httpx.AsyncClient(base_url=base_url.rstrip("/"), timeout=timeout_s, transport=transport)
        self.approval_key = approval_key

    async def __aenter__(self) -> ApiClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.http.aclose()

    async def health(self) -> dict[str, Any]:
        r = await self.http.get(f"{PREFIJO}/health")
        r.raise_for_status()
        cuerpo: dict[str, Any] = r.json()
        return cuerpo

    async def crear_thread(self, titulo: str | None = None) -> str:
        r = await self.http.post(f"{PREFIJO}/threads", json={"title": titulo} if titulo else None)
        r.raise_for_status()
        return str(r.json()["thread_id"])

    async def crear_run(
        self,
        thread_id: str,
        mensaje: str,
        *,
        licitacion_id: str | None = None,
        as_of_date: date | None = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        body: dict[str, Any] = {"message": mensaje}
        if licitacion_id:
            body["licitacion_id"] = licitacion_id
        if as_of_date:
            body["as_of_date"] = as_of_date.isoformat()
        return await self.http.post(f"{PREFIJO}/threads/{thread_id}/runs", json=body, headers=headers)

    async def run(self, run_id: str) -> dict[str, Any]:
        r = await self.http.get(f"{PREFIJO}/runs/{run_id}")
        r.raise_for_status()
        cuerpo: dict[str, Any] = r.json()
        return cuerpo

    async def aprobar(self, run_id: str, decision: dict[str, Any]) -> None:
        if not self.approval_key:
            raise RuntimeError("Falta APPROVAL_API_KEY en el .env: sin ella no se puede aprobar.")
        r = await self.http.post(
            f"{PREFIJO}/runs/{run_id}/approval", json=decision, headers={"X-Approval-Key": self.approval_key}
        )
        r.raise_for_status()

    async def eventos(self, run_id: str) -> list[dict[str, Any]]:
        """Relee el stream SSE de un run terminado: el servidor manda todo y cierra."""
        eventos: list[dict[str, Any]] = []
        async with self.http.stream("GET", f"{PREFIJO}/runs/{run_id}/stream", timeout=60) as r:
            r.raise_for_status()
            async for linea in r.aiter_lines():
                if linea.startswith("data:"):
                    eventos.append(json.loads(linea[5:].strip()))
        return eventos

    async def seguir(self, corrida: Corrida, politica: Politica, *, timeout_s: float) -> Corrida:
        """Polling con backoff hasta un estado terminal, aplicando la política en cada pausa."""
        inicio = time.perf_counter()
        espera, pausa_desde = 0.5, None
        while time.perf_counter() - inicio < timeout_s:
            corrida.run = await self.run(corrida.run_id)
            corrida.status = corrida.run["status"]
            if corrida.status == "AWAITING_APPROVAL":
                pausa_desde = pausa_desde or time.perf_counter()
                pausa = corrida.run.get("pending_action") or {}
                decision = await politica(pausa)
                corrida.pausas.append({"fase": pausa.get("fase"), "motivo": pausa.get("motivo"), "decision": decision})
                if decision is None:
                    break  # se deja en pausa a propósito
                await self.aprobar(corrida.run_id, decision)
                corrida.espera_aprobacion_s += time.perf_counter() - pausa_desde
                pausa_desde, espera = None, 0.5
                continue
            if corrida.status in TERMINALES:
                break
            await asyncio.sleep(espera)
            espera = min(espera * 1.5, 4.0)  # backoff: no martillar la API
        else:
            corrida.status = "TIMEOUT_DEL_CLIENTE"
        corrida.latencia_s = round(time.perf_counter() - inicio, 2)
        if corrida.status in TERMINALES:
            corrida.eventos = await self.eventos(corrida.run_id)
        return corrida


async def fechas_de_referencia(dias_antes: int) -> dict[str, date]:
    """{licitacion_id: apertura − N días} desde metadata.csv. Las 12 licitaciones ya cerraron: con
    esta fecha de referencia el análisis se hace "como si" faltaran N días para la apertura (ADR 0010)."""
    from backend.core.config import get_settings
    from backend.rag.loaders import load_pliegos_metadata

    metadatos = await load_pliegos_metadata(get_settings().pliegos_metadata_path)
    return {lid: m.fecha_apertura - timedelta(days=dias_antes) for lid, m in metadatos.items() if m.fecha_apertura}


def percentil(valores: list[float], p: float) -> float | None:
    """Percentil con interpolación lineal (como numpy.percentile por defecto)."""
    if not valores:
        return None
    datos = sorted(valores)
    k = (len(datos) - 1) * p / 100
    inferior = int(k)
    superior = min(inferior + 1, len(datos) - 1)
    return round(datos[inferior] + (datos[superior] - datos[inferior]) * (k - inferior), 3)
