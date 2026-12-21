"""Smoke test de punta a punta contra la API desplegada: 6 casos con LLMs, Voyage y Redis reales.

Uso (con el stack levantado: ./run.ps1, ./run.sh o docker compose up -d):
    python scripts/smoke_test.py
    python scripts/smoke_test.py --base-url http://localhost:8000 --solo 2 5
    python scripts/smoke_test.py --licitacion pliego-inpi-2026-101-0006 --hitl-licitacion pliego-incucai-2026-67-0008

Casos (consigna §9):
  1. elegibilidad completa (aprueba el presupuesto, RECHAZA registrar la oportunidad);
  2. pregunta sobre normativa;
  3. comparación entre dos licitaciones;
  4. HITL aprobado (pausa -> POST /approval -> reanuda -> registra la oportunidad);
  5. pregunta fuera de alcance (termina rápido y barato);
  6. falla forzada del vector store (header X-Fault-Injection) -> FAILED con la traza en ERROR;
  7. proceso cerrado SIN fecha de referencia -> "análisis retrospectivo", sin castigar a la empresa.

Fecha de referencia (ADR 0010): las 12 licitaciones ya cerraron, así que los casos 1 y 4 mandan
as_of_date = apertura − 7 días (de metadata.csv; --dias-antes) para mostrar el análisis completo.

Cada caso verifica el estado final, los artefactos y el stream SSE (relee los eventos del run).
Imprime una tabla, guarda docs/smoke_results.md y deja el proyecto y el rango horario para
encontrar las trazas en Phoenix. Cuesta dinero real (~USD 0,6 en total con los precios del .env).
Sale con código 0 solo si todos los casos pasan.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.core.config import get_settings
from scripts.api_client import ApiClient, Corrida, Politica, aprobar_todo, fechas_de_referencia

BASE_DIR = Path(__file__).resolve().parents[1]
RECOMENDACIONES = {"PRESENTARSE", "PRESENTARSE_CON_RIESGOS", "NO_PRESENTARSE"}


@dataclass
class Chequeo:
    nombre: str
    ok: bool
    detalle: str = ""
    # Los que dependen de la redacción del LLM informan (⚠) pero no hacen fallar el caso.
    obligatorio: bool = True


@dataclass
class Caso:
    numero: int
    nombre: str
    mensaje: str
    verificar: Callable[[Corrida], list[Chequeo]]
    licitacion_id: str | None = None
    politica: Politica = aprobar_todo
    headers: dict[str, str] = field(default_factory=dict)
    as_of_date: date | None = None


@dataclass
class Resultado:
    caso: Caso
    corrida: Corrida | None
    chequeos: list[Chequeo]
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None and all(c.ok for c in self.chequeos if c.obligatorio)


# --- chequeos reutilizables -------------------------------------------------------------
def estado(c: Corrida, *esperados: str) -> Chequeo:
    detalle = c.status
    if c.run.get("error"):
        detalle += f" ({c.run['error']['type']}: {c.run['error']['message'][:120]})"
    return Chequeo(f"estado ∈ {{{', '.join(esperados)}}}", c.status in esperados, detalle)


def stream_completo(c: Corrida, cierre: str = "run.completed") -> list[Chequeo]:
    tipos = c.tipos_de_evento
    ids_ok = all(e.get("run_id") == c.run_id for e in c.eventos)
    return [
        Chequeo("SSE: abre con run.started", bool(tipos) and tipos[0] == "run.started", f"{len(tipos)} eventos"),
        Chequeo(f"SSE: cierra con {cierre}", bool(tipos) and tipos[-1] == cierre, tipos[-1] if tipos else "-"),
        Chequeo("SSE: todos los eventos llevan el run_id", ids_ok),
    ]


def respuesta_con_citas(c: Corrida) -> list[Chequeo]:
    respuesta = c.run.get("final_answer") or ""
    fuentes = (c.run.get("result") or {}).get("sources") or []
    return [
        Chequeo("hay respuesta final", len(respuesta) > 40, f"{len(respuesta)} caracteres"),
        Chequeo(
            "la respuesta cita fuentes [doc_id p.N]", bool(fuentes) and "p." in respuesta, f"{len(fuentes)} fuentes"
        ),
        Chequeo("hay tokens en streaming", "token" in c.tipos_de_evento),
    ]


def fecha_y_portal(c: Corrida, as_of: date | None) -> list[Chequeo]:
    """Casos con fecha de referencia anterior a la apertura: análisis "abierto" con la apertura del portal."""
    r = c.run.get("result") or {}
    informe = r.get("eligibility") or {}
    req = r.get("requirements") or {}
    portal = {d["campo"]: d for d in req.get("datos_portal") or []}
    plazo: dict[str, Any] = next((e for e in informe.get("evaluaciones") or [] if e["categoria"] == "plazo"), {})
    respuesta = c.run.get("final_answer") or ""
    esperada = as_of.isoformat() if as_of else None
    return [
        Chequeo("el run usó la fecha de referencia", c.run.get("as_of_date") == esperada, str(esperada)),
        Chequeo(
            "informe medido contra esa fecha",
            informe.get("fecha_referencia") == esperada,
            str(informe.get("fecha_referencia")),
        ),
        Chequeo("proceso abierto a esa fecha (no retrospectivo)", informe.get("proceso_cerrado") is False),
        Chequeo("plazo de apertura evaluado: cumple", plazo.get("estado") == "cumple", str(plazo.get("evidencia"))),
        Chequeo(
            "hay fecha de apertura (pliego o portal COMPR.AR)",
            bool((req.get("plazos") or {}).get("fecha_apertura")),
            str(portal.get("fecha_apertura", {}).get("valor", "del pliego")),
        ),
        Chequeo(
            "la respuesta cita el portal",
            "fecha_apertura" not in portal or "(metadata.csv)]" in respuesta,
            "depende de la redacción del LLM",
            obligatorio=False,
        ),
    ]


def docs_citados(c: Corrida) -> set[str]:
    fuentes = (c.run.get("result") or {}).get("sources") or []
    return {f.strip("[]").rsplit(" p.", 1)[0] for f in fuentes}


# --- casos -----------------------------------------------------------------------------------
def verificar_elegibilidad(c: Corrida, as_of: date | None) -> list[Chequeo]:
    r = c.run.get("result") or {}
    informe = r.get("eligibility") or {}
    recomendacion = informe.get("recomendacion")
    puntaje = informe.get("puntaje")
    fases = [p["fase"] for p in c.pausas]
    chequeos = [
        # Sin acción propuesta (NO_PRESENTARSE) termina DONE; con acción rechazada, REJECTED.
        estado(c, "DONE", "REJECTED"),
        Chequeo("hay requisitos extraídos", bool(r.get("requirements"))),
        Chequeo("recomendación válida", recomendacion in RECOMENDACIONES, str(recomendacion)),
        Chequeo("puntaje entre 0 y 100", isinstance(puntaje, int | float) and 0 <= puntaje <= 100, str(puntaje)),
        calculos_si_hay_datos(r),
        Chequeo("participó eligibility_agent", "eligibility" in (r.get("agents") or []), str(r.get("agents"))),
        Chequeo(
            "si propuso registrar, quedó rechazado (no se ejecutó)",
            "accion" not in fases or (c.status == "REJECTED" and not r.get("executed_action")),
            f"pausas: {fases}",
        ),
    ]
    return chequeos + fecha_y_portal(c, as_of) + respuesta_con_citas(c) + stream_completo(c)


def calculos_si_hay_datos(r: dict[str, Any]) -> Chequeo:
    """Los cálculos son deterministas y solo existen si el pliego da sus entradas: garantía en
    pesos (monto + %), días hasta la apertura (fecha) o antecedentes (experiencia exigida). Sin
    esos datos, cero cálculos es lo correcto: exigir uno empujaría a inventarlo."""
    req = r.get("requirements") or {}
    plazos = req.get("plazos") or {}
    calculables = [
        nombre
        for nombre, hay in (
            ("garantía", req.get("monto_estimado_ars") is not None and req.get("garantia_oferta_pct") is not None),
            ("días a la apertura", plazos.get("fecha_apertura") is not None),
            ("antecedentes", bool(req.get("experiencia_exigida"))),
        )
        if hay
    ]
    n = len(r.get("calculations") or [])
    if not calculables:
        return Chequeo("cálculos deterministas (si hay datos)", n == 0, "el pliego no da entradas para calcular")
    return Chequeo("cálculos deterministas (si hay datos)", n > 0, f"{n} cálculo(s); calculables: {calculables}")


async def rechazar_registro(pausa: dict[str, Any]) -> dict[str, Any]:
    if pausa.get("fase") == "accion":
        return {"approved": False, "approver": "smoke.test", "comment": "Prueba: no registrar."}
    return await aprobar_todo(pausa)


def verificar_normativa(c: Corrida) -> list[Chequeo]:
    normativa = {d for d in docs_citados(c) if not d.startswith("pliego-")}
    return [
        estado(c, "DONE"),
        Chequeo("cita normativa (no pliegos)", bool(normativa), ", ".join(sorted(normativa)) or "-"),
        *respuesta_con_citas(c),
        *stream_completo(c),
    ]


def verificar_comparacion(licitaciones: tuple[str, str]) -> Callable[[Corrida], list[Chequeo]]:
    def verificar(c: Corrida) -> list[Chequeo]:
        citados = docs_citados(c)
        faltan = [lid for lid in licitaciones if lid not in citados]
        return [
            estado(c, "DONE"),
            Chequeo("cita las DOS licitaciones", not faltan, f"faltan: {faltan}" if faltan else "ambas"),
            *respuesta_con_citas(c),
            *stream_completo(c),
        ]

    return verificar


def verificar_hitl(c: Corrida, as_of: date | None) -> list[Chequeo]:
    r = c.run.get("result") or {}
    accion = r.get("executed_action") or {}
    informe = r.get("eligibility") or {}
    fases = [p["fase"] for p in c.pausas]
    return [
        estado(c, "DONE"),
        # Exige la pausa de la ACCIÓN (no basta la del presupuesto): sin informe de elegibilidad
        # no hay nada que registrar. Si la recomendación es NO_PRESENTARSE no se propone la
        # acción: probar con otra licitación (--hitl-licitacion).
        Chequeo("hubo informe de elegibilidad", bool(informe), str(informe.get("recomendacion"))),
        Chequeo("se pausó para aprobar registrar la oportunidad", "accion" in fases, f"pausas: {fases}"),
        Chequeo("SSE: emitió hitl.required", "hitl.required" in c.tipos_de_evento),
        Chequeo("el run registra las aprobaciones", len(c.run.get("approvals") or []) == len(c.pausas)),
        Chequeo(
            "reanudó en el mismo run (un run.started por tramo)",
            sum(1 for e in c.eventos if e["type"] == "run.started") == len(c.pausas) + 1,
        ),
        Chequeo(
            "registró la oportunidad con el responsable",
            accion.get("responsable") == "qa.bot",
            str(accion.get("licitacion_id")),
        ),
        *fecha_y_portal(c, as_of),
        *stream_completo(c),
    ]


def verificar_retrospectivo(c: Corrida) -> list[Chequeo]:
    r = c.run.get("result") or {}
    informe = r.get("eligibility") or {}
    plazos_incumplidos = [
        e for e in informe.get("evaluaciones") or [] if e["categoria"] == "plazo" and e["estado"] == "no_cumple"
    ]
    avisos = informe.get("avisos") or []
    return [
        estado(c, "DONE", "REJECTED"),
        Chequeo("sin fecha de referencia: usa hoy", c.run.get("as_of_date") is None),
        Chequeo("informe marcado proceso_cerrado", informe.get("proceso_cerrado") is True),
        Chequeo("el plazo vencido NO cuenta como incumplimiento", not plazos_incumplidos),
        Chequeo("aviso de análisis retrospectivo en el informe", any("retrospectivo" in a for a in avisos)),
        Chequeo(
            "la respuesta dice 'análisis retrospectivo'",
            "análisis retrospectivo" in (c.run.get("final_answer") or "").lower(),
        ),
        *stream_completo(c),
    ]


def verificar_fuera_de_alcance(c: Corrida) -> list[Chequeo]:
    r = c.run.get("result") or {}
    return [
        estado(c, "DONE"),
        Chequeo("marcada fuera de alcance", bool(r.get("out_of_scope"))),
        Chequeo("sin pausas de aprobación", not c.pausas),
        Chequeo("costo bajo (< USD 0,01)", c.costo_usd < 0.01, f"USD {c.costo_usd:.4f}"),
        Chequeo("hay respuesta final", bool(c.run.get("final_answer"))),
        *stream_completo(c),
    ]


def verificar_falla(c: Corrida) -> list[Chequeo]:
    error = c.run.get("error") or {}
    ultimo = c.eventos[-1] if c.eventos else {}
    return [
        estado(c, "FAILED"),
        Chequeo("error.type = vector_store_error", error.get("type") == "vector_store_error", str(error.get("type"))),
        Chequeo("sin respuesta inventada", not c.run.get("final_answer")),
        Chequeo("SSE: cierra con run.failed", ultimo.get("type") == "run.failed"),
        Chequeo(
            "tiene trace_id (traza en ERROR en Phoenix)",
            bool(c.run.get("trace_id")),
            str(c.run.get("trace_id") or "sin traza: ¿Phoenix activo?"),
        ),
    ]


def armar_casos(args: argparse.Namespace, referencias: dict[str, date] | None = None) -> list[Caso]:
    a, b = args.comparar
    referencias = referencias or {}
    ref_1, ref_4 = referencias.get(args.licitacion), referencias.get(args.hitl_licitacion)
    return [
        Caso(
            1,
            "Elegibilidad completa",
            "¿Nos conviene presentarnos a esta licitación? ¿Cumplimos los requisitos? "
            "Calculá la garantía de oferta en pesos si el pliego da el monto.",
            lambda c: verificar_elegibilidad(c, ref_1),
            licitacion_id=args.licitacion,
            politica=rechazar_registro,
            as_of_date=ref_1,
        ),
        Caso(
            2,
            "Normativa",
            "¿Qué dice la normativa sobre la impugnación del dictamen de evaluación y en qué plazo se puede presentar?",
            verificar_normativa,
        ),
        Caso(
            3,
            "Comparación de dos licitaciones",
            f"Compará los requisitos de experiencia y de personal de las licitaciones {a} y {b}.",
            verificar_comparacion((a, b)),
        ),
        Caso(
            4,
            "HITL aprobado",
            "Analizá si nos conviene presentarnos y, si corresponde, registrala como oportunidad.",
            lambda c: verificar_hitl(c, ref_4),
            licitacion_id=args.hitl_licitacion,
            as_of_date=ref_4,
        ),
        Caso(
            5, "Fuera de alcance", "¿Cuál es la mejor receta de locro para el 25 de mayo?", verificar_fuera_de_alcance
        ),
        Caso(
            6,
            "Falla forzada del vector store",
            "¿Qué garantía de oferta exige la normativa?",
            verificar_falla,
            headers={"X-Fault-Injection": "vector_store"},
        ),
        Caso(
            7,
            "Proceso cerrado (retrospectivo)",
            "¿Nos conviene presentarnos a esta licitación? ¿Cumplimos los requisitos?",
            verificar_retrospectivo,
            licitacion_id=args.licitacion,
            politica=rechazar_registro,
        ),
    ]


# --- ejecución ---------------------------------------------------------------------------------
async def correr_caso(api: ApiClient, caso: Caso, timeout_s: float) -> Resultado:
    thread_id = await api.crear_thread(f"Smoke {caso.numero}: {caso.nombre}")
    r = await api.crear_run(
        thread_id, caso.mensaje, licitacion_id=caso.licitacion_id, as_of_date=caso.as_of_date, headers=caso.headers
    )
    if r.status_code != 202:
        cuerpo = r.json() if r.headers.get("content-type", "").endswith("json") else {}
        pista = ""
        if caso.headers.get("X-Fault-Injection") and r.status_code == 400:
            pista = " -> la API necesita ENABLE_FAULT_INJECTION=true (el compose la activa por defecto)."
        return Resultado(caso, None, [], f"POST /runs respondió {r.status_code}: {cuerpo.get('detail')}{pista}")
    corrida = Corrida(run_id=r.json()["run_id"], thread_id=thread_id)
    await api.seguir(corrida, caso.politica, timeout_s=timeout_s)
    return Resultado(caso, corrida, caso.verificar(corrida))


def imprimir(resultados: list[Resultado]) -> None:
    print("\n" + "=" * 104)
    print(f"{'#':<3}{'caso':<34}{'resultado':<11}{'estado':<20}{'latencia s':>11}{'costo USD':>11}  trace_id")
    for res in resultados:
        c = res.corrida
        print(
            f"{res.caso.numero:<3}{res.caso.nombre:<34}{'OK' if res.ok else 'FALLA':<11}"
            f"{(c.status if c else '-'):<20}{(c.latencia_s if c else 0):>11}"
            f"{(c.costo_usd if c else 0):>11.4f}  {(c.run.get('trace_id') if c else None) or '-'}"
        )
        if res.error:
            print(f"     ✗ {res.error}")
        for ch in res.chequeos:
            if not ch.ok:
                print(f"     {'✗' if ch.obligatorio else '⚠'} {ch.nombre}: {ch.detalle}")
    print("=" * 104)


def reporte_md(resultados: list[Resultado], meta: dict[str, Any]) -> str:
    ok = sum(r.ok for r in resultados)
    lineas = [
        "# Resultados del smoke test",
        "",
        f"Generado por `scripts/smoke_test.py` el {meta['fin_local']}. **{ok}/{len(resultados)} casos OK.**",
        "",
        "## Dónde ver las trazas en Phoenix",
        "",
        f"- UI: {meta['phoenix_url']} → proyecto **`{meta['proyecto']}`**",
        f"- Rango horario: {meta['inicio_local']} → {meta['fin_local']} "
        f"(UTC: {meta['inicio_utc']} → {meta['fin_utc']})",
        "- Cada fila trae el `trace_id`; el `session.id` de cada traza es el `thread_id` de la conversación.",
        "- El caso 6 es el run FAILED: su span raíz `run.execute` queda en **ERROR** con la excepción adjunta.",
        "",
        "## Resumen",
        "",
        "| # | Caso | Resultado | Estado | Latencia (s) | Espera HITL (s) | Costo (USD) | LLM calls | trace_id |",
        "|---|---|---|---|---:|---:|---:|---:|---|",
    ]
    for r in resultados:
        c = r.corrida
        if c is None:
            lineas.append(f"| {r.caso.numero} | {r.caso.nombre} | ❌ | - | - | - | - | - | - |")
            continue
        uso = c.run.get("usage") or {}
        lineas.append(
            f"| {r.caso.numero} | {r.caso.nombre} | {'✅' if r.ok else '❌'} | {c.status} | {c.latencia_s} | "
            f"{round(c.espera_aprobacion_s, 2)} | {c.costo_usd:.4f} | {uso.get('llm_calls', 0)} | "
            f"`{c.run.get('trace_id') or '-'}` |"
        )
    lineas += ["", "## Detalle por caso", ""]
    for r in resultados:
        c = r.corrida
        lineas += [f"### {r.caso.numero}. {r.caso.nombre}", "", f"> {r.caso.mensaje}", ""]
        if r.error:
            lineas += [f"- ❌ {r.error}", ""]
            continue
        if c is None:
            continue
        res = c.run.get("result") or {}
        lineas += [
            f"- run `{c.run_id}` · thread `{c.thread_id}` · agentes: {', '.join(res.get('agents') or []) or '-'}",
            f"- fecha de referencia (as_of_date): {c.run.get('as_of_date') or 'hoy'}",
            f"- pausas HITL: {', '.join(str(p['fase']) for p in c.pausas) or 'ninguna'}"
            f" · eventos SSE: {len(c.eventos)}",
            "",
        ]
        lineas += [
            f"- {'✅' if ch.ok else ('❌' if ch.obligatorio else '⚠️')} {ch.nombre}"
            + (f" — {ch.detalle}" if ch.detalle else "")
            for ch in r.chequeos
        ]
        if c.run.get("final_answer"):
            extracto = c.run["final_answer"][:600].replace("\n", " ")
            lineas += ["", f"<details><summary>Respuesta (extracto)</summary>\n\n{extracto}…\n\n</details>"]
        lineas.append("")
    return "\n".join(lineas)


async def main(args: argparse.Namespace) -> int:
    settings = get_settings()
    clave = settings.approval_api_key.get_secret_value() if settings.approval_api_key else None
    referencias = await fechas_de_referencia(args.dias_antes)
    casos = [c for c in armar_casos(args, referencias) if not args.solo or c.numero in args.solo]
    async with ApiClient(args.base_url, approval_key=clave) as api:
        try:
            salud = await api.health()
        except Exception as exc:  # el mensaje es para quien corre el script
            print(f"La API no responde en {args.base_url} ({type(exc).__name__}). ¿Levantaste el stack?")
            return 2
        print(
            f"API {salud.get('status')} · componentes: "
            + ", ".join(f"{k}={v['status']}" for k, v in salud.get("components", {}).items())
        )
        if not clave and any(c.numero in (1, 4) for c in casos):
            print("Falta APPROVAL_API_KEY en el .env: los casos con aprobación no pueden completarse.")
            return 2
        inicio = datetime.now(UTC)
        resultados = []
        for i, caso in enumerate(casos, 1):  # en serie: cada traza queda aislada y el rango horario es claro
            print(f"[{i}/{len(casos)}] caso {caso.numero}: {caso.nombre}…", flush=True)
            try:
                resultados.append(await correr_caso(api, caso, args.timeout))
            except Exception as exc:  # un caso roto no frena a los demás
                resultados.append(Resultado(caso, None, [], f"{type(exc).__name__}: {exc}"))
        fin = datetime.now(UTC)

    imprimir(resultados)
    fmt = "%Y-%m-%d %H:%M:%S"
    meta = {
        "proyecto": settings.phoenix_project_name,
        "phoenix_url": "http://localhost:6006",
        "inicio_utc": inicio.strftime(fmt),
        "fin_utc": fin.strftime(fmt),
        "inicio_local": inicio.astimezone().strftime(fmt + " %z"),
        "fin_local": fin.astimezone().strftime(fmt + " %z"),
    }
    salida = Path(args.out)
    # Script de CLI: el loop ya terminó su trabajo, escribir el reporte en sync es inocuo.
    salida.parent.mkdir(parents=True, exist_ok=True)
    salida.write_text(reporte_md(resultados, meta), encoding="utf-8")  # noqa: ASYNC240
    total = sum(r.corrida.costo_usd for r in resultados if r.corrida)
    print(f"Costo total: USD {total:.4f} · reporte en {salida}")
    print(
        f"Phoenix: http://localhost:6006 → proyecto '{meta['proyecto']}', "
        f"entre {meta['inicio_local']} y {meta['fin_local']}"
    )
    return 0 if all(r.ok for r in resultados) else 1


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Smoke test de punta a punta contra la API.")
    p.add_argument("--base-url", default="http://localhost:8000")
    p.add_argument("--licitacion", default="pliego-inpi-2026-101-0006", help="Caso 1 (elegibilidad).")
    # Caso 4: tiene que ser una licitación que el perfil NO descarte (con NO_PRESENTARSE no se propone
    # registrar nada). INPI dio PRESENTARSE_CON_RIESGOS en la corrida del 2026-12-20; INCUCAI, NO_PRESENTARSE.
    p.add_argument("--hitl-licitacion", default="pliego-inpi-2026-101-0006", help="Caso 4 (HITL aprobado).")
    p.add_argument(
        "--comparar",
        nargs=2,
        default=("pliego-mininterior-2025-81-0014", "pliego-minseguridad-2024-347-0015"),
        metavar=("LICITACION_A", "LICITACION_B"),
    )
    p.add_argument("--solo", nargs="*", type=int, help="Correr solo estos casos (p. ej. --solo 2 5 6).")
    p.add_argument(
        "--dias-antes", type=int, default=7, help="Casos 1 y 4: fecha de referencia = apertura − N días (ADR 0010)."
    )
    p.add_argument("--timeout", type=float, default=600, help="Timeout por caso, en segundos.")
    p.add_argument("--out", default=str(BASE_DIR / "docs" / "smoke_results.md"))
    return p.parse_args()


if __name__ == "__main__":
    sys.exit(asyncio.run(main(parse_args())))
