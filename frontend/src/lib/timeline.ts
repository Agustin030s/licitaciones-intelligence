// Reduce la secuencia de eventos SSE de un run al estado que se dibuja: la línea de tiempo de
// agentes, el texto que llega token a token, la pausa HITL y el cierre. Función pura: la
// misma secuencia de eventos da siempre el mismo estado (y se testea sin navegador).
import type { ErrorInfo, RunEvent, RunStatus, Usage } from "../api/types";

export interface PasoHerramienta {
  tool: string;
  args: Record<string, unknown>;
  ok: boolean | null; // null = todavía corriendo
  summary: string;
  durationMs: number | null;
}

export interface PasoAgente {
  agent: string;
  instruction: string | null;
  startedAt: string;
  durationMs: number | null; // null = trabajando
  summary: string;
  tools: PasoHerramienta[];
}

export interface Pausa {
  action: string;
  reason: string;
  estimatedCostUsd: number | null;
}

export interface EstadoRun {
  pasos: PasoAgente[];
  borrador: string; // tokens del sintetizador en vivo
  citas: { docId: string; page: number }[];
  pausa: Pausa | null;
  status: RunStatus | null; // solo lo que dicen los eventos de cierre
  finalAnswer: string | null;
  usage: Usage | null;
  error: ErrorInfo | null;
  reanudaciones: number;
  ultimoId: string | null;
}

export const estadoInicial: EstadoRun = {
  pasos: [],
  borrador: "",
  citas: [],
  pausa: null,
  status: null,
  finalAnswer: null,
  usage: null,
  error: null,
  reanudaciones: 0,
  ultimoId: null,
};

const actualizarUltimo = (pasos: PasoAgente[], agent: string, cambio: (p: PasoAgente) => PasoAgente) => {
  const i = pasos.findLastIndex((p) => p.agent === agent);
  return i === -1 ? pasos : pasos.map((p, j) => (j === i ? cambio(p) : p));
};

export function reducirEvento(s: EstadoRun, e: RunEvent): EstadoRun {
  const base = { ...s, ultimoId: e.id ?? s.ultimoId };
  switch (e.type) {
    case "run.started":
      return e.resumed ? { ...base, pausa: null, reanudaciones: s.reanudaciones + 1 } : base;
    case "agent.started":
      return {
        ...base,
        pausa: null,
        // Si el validador pide reescribir, el sintetizador vuelve a empezar: se descarta el borrador.
        borrador: e.agent === "synthesizer" ? "" : s.borrador,
        pasos: [
          ...s.pasos,
          { agent: e.agent, instruction: e.instruction ?? null, startedAt: e.ts, durationMs: null, summary: "", tools: [] },
        ],
      };
    case "agent.finished":
      return {
        ...base,
        pasos: actualizarUltimo(s.pasos, e.agent, (p) => ({ ...p, durationMs: e.duration_ms, summary: e.summary })),
      };
    case "tool.called":
      return {
        ...base,
        pasos: actualizarUltimo(s.pasos, e.agent, (p) => ({
          ...p,
          tools: [...p.tools, { tool: e.tool, args: e.args, ok: null, summary: "", durationMs: null }],
        })),
      };
    case "tool.result":
      return {
        ...base,
        pasos: actualizarUltimo(s.pasos, e.agent, (p) => {
          const i = p.tools.findLastIndex((t) => t.tool === e.tool && t.ok === null);
          const resultado = { ok: e.ok, summary: e.summary, durationMs: e.duration_ms ?? null };
          const tools =
            i === -1
              ? [...p.tools, { tool: e.tool, args: {}, ...resultado }]
              : p.tools.map((t, j) => (j === i ? { ...t, ...resultado } : t));
          return { ...p, tools };
        }),
      };
    case "token":
      return { ...base, borrador: s.borrador + e.text };
    case "citation":
      return s.citas.some((c) => c.docId === e.doc_id && c.page === e.page)
        ? base
        : { ...base, citas: [...s.citas, { docId: e.doc_id, page: e.page }] };
    case "hitl.required":
      return { ...base, pausa: { action: e.action, reason: e.reason, estimatedCostUsd: e.estimated_cost_usd } };
    case "run.completed":
      return { ...base, pausa: null, status: e.status, finalAnswer: e.final_answer, usage: e.usage };
    case "run.failed":
      return { ...base, pausa: null, status: "FAILED", error: e.error };
    default:
      return base;
  }
}

// --- ruta de agentes (una línea con un paso por agente) -------------------------------------------
export type EstadoPaso = "pendiente" | "en_curso" | "hecho" | "fallo";

export interface PasoRuta {
  agent: string;
  estado: EstadoPaso;
  durationMs: number;
  tools: string[];
  detalles: PasoAgente[];
}

// Nodos de control que no son "agentes" del recorrido: su efecto se ve en la tarjeta de aprobación.
const FUERA_DE_RUTA = new Set(["hitl", "cost_control"]);
// Siempre cierran el recorrido (salvo fuera de alcance): mientras corre, se muestran pendientes.
const COLA = ["synthesizer", "validation"];

export function pasosRuta(pasos: PasoAgente[], opciones: { activo: boolean; fallo: boolean }): PasoRuta[] {
  const porAgente = new Map<string, PasoRuta>();
  for (const p of pasos) {
    if (FUERA_DE_RUTA.has(p.agent)) continue;
    const paso = porAgente.get(p.agent) ?? { agent: p.agent, estado: "hecho" as EstadoPaso, durationMs: 0, tools: [], detalles: [] };
    paso.durationMs += p.durationMs ?? 0;
    paso.tools.push(...p.tools.map((t) => t.tool));
    paso.detalles.push(p);
    if (p.durationMs === null) paso.estado = opciones.fallo ? "fallo" : opciones.activo ? "en_curso" : "hecho";
    porAgente.set(p.agent, paso);
  }
  // El supervisor primero (coordina todo), la síntesis y la validación al final.
  const orden = [...porAgente.values()].sort((a, b) => peso(a.agent) - peso(b.agent));
  if (opciones.activo && orden.length) {
    for (const agent of COLA) {
      if (!porAgente.has(agent)) orden.push({ agent, estado: "pendiente", durationMs: 0, tools: [], detalles: [] });
    }
  }
  return orden;
}

function peso(agent: string): number {
  if (agent === "supervisor") return -1;
  const i = COLA.indexOf(agent);
  return i === -1 ? 0 : 100 + i;
}
