import { describe, expect, it } from "vitest";
import type { RunEvent } from "../api/types";
import { estadoInicial, reducirEvento } from "../lib/timeline";

const ts = "2026-12-20T00:00:00Z";
const ev = (e: Record<string, unknown>, id?: string) => ({ run_id: "r1", ts, id, ...e }) as RunEvent;

const reducir = (eventos: RunEvent[]) => eventos.reduce(reducirEvento, estadoInicial);

describe("reducirEvento", () => {
  it("arma la línea de tiempo con agentes, herramientas y duraciones", () => {
    const s = reducir([
      ev({ type: "run.started", thread_id: "t", resumed: false }, "1-0"),
      ev({ type: "agent.started", agent: "eligibility", instruction: "Evaluá" }),
      ev({ type: "tool.called", agent: "eligibility", tool: "dias_hasta", args: { fecha: "2026-09-03" } }),
      ev({ type: "tool.result", agent: "eligibility", tool: "dias_hasta", ok: true, summary: "7 días", duration_ms: 3 }),
      ev({ type: "agent.finished", agent: "eligibility", duration_ms: 1500, summary: "Informe listo" }, "5-0"),
    ]);
    expect(s.ultimoId).toBe("5-0");
    expect(s.pasos).toHaveLength(1);
    expect(s.pasos[0]).toMatchObject({ agent: "eligibility", durationMs: 1500, summary: "Informe listo" });
    expect(s.pasos[0].tools[0]).toMatchObject({ tool: "dias_hasta", ok: true, summary: "7 días", durationMs: 3 });
  });

  it("descarta el borrador cuando el sintetizador reescribe", () => {
    const s = reducir([
      ev({ type: "agent.started", agent: "synthesizer" }),
      ev({ type: "token", text: "Primer " }),
      ev({ type: "token", text: "borrador" }),
      ev({ type: "agent.started", agent: "validation" }),
      ev({ type: "agent.started", agent: "synthesizer" }),
      ev({ type: "token", text: "Versión final" }),
    ]);
    expect(s.borrador).toBe("Versión final");
  });

  it("pausa HITL, reanudación y cierre", () => {
    let s = reducir([
      ev({ type: "hitl.required", action: "registrar_oportunidad", reason: "Registrar", estimated_cost_usd: null, payload: {} }),
    ]);
    expect(s.pausa?.action).toBe("registrar_oportunidad");
    s = reducirEvento(s, ev({ type: "run.started", thread_id: "t", resumed: true }));
    expect(s.pausa).toBeNull();
    expect(s.reanudaciones).toBe(1);
    s = reducirEvento(s, ev({ type: "run.failed", error: { type: "vector_store_error", message: "caído" } }));
    expect(s.status).toBe("FAILED");
    expect(s.error?.type).toBe("vector_store_error");
  });

  it("no repite citas", () => {
    const c = ev({ type: "citation", doc_id: "pliego-x", page: 2, snippet: "" });
    expect(reducir([c, c]).citas).toEqual([{ docId: "pliego-x", page: 2 }]);
  });
});

describe("pasosRuta", () => {
  it("un paso por agente, supervisor primero, y síntesis y validación pendientes mientras corre", async () => {
    const { pasosRuta } = await import("../lib/timeline");
    const s = reducir([
      ev({ type: "agent.started", agent: "supervisor" }),
      ev({ type: "agent.finished", agent: "supervisor", duration_ms: 800, summary: "" }),
      ev({ type: "agent.started", agent: "research" }),
      ev({ type: "tool.called", agent: "research", tool: "buscar_en_pliegos", args: {} }),
      ev({ type: "agent.started", agent: "supervisor" }),
    ]);
    const pasos = pasosRuta(s.pasos, { activo: true, fallo: false });
    expect(pasos.map((p) => [p.agent, p.estado])).toEqual([
      ["supervisor", "en_curso"],
      ["research", "en_curso"],
      ["synthesizer", "pendiente"],
      ["validation", "pendiente"],
    ]);
    expect(pasos[1].tools).toEqual(["buscar_en_pliegos"]);
  });
});
