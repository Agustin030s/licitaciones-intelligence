import { describe, expect, it } from "vitest";
import type { DocumentOut, ThreadOut } from "../api/types";
import {
  agruparPorFecha,
  ESTADO_RUN,
  etiquetaCita,
  nombreDocumento,
  resumenHerramientas,
  subtituloConversacion,
  tituloConversacion,
  usd,
} from "../lib/presentacion";

const doc = {
  doc_id: "pliego-mininterior-2025-81-0014",
  doc_type: "pliego",
  numero_proceso: "81-0014-LPU25",
  titulo_corto: "Desarrollo de software, Ministerio del Interior",
  documento_gde: "PLIEG-2025-75375487-APN-DCYS#MI",
} as DocumentOut;
const docs = new Map([[doc.doc_id, doc]]);

const thread = (cambios: Partial<ThreadOut>): ThreadOut => ({
  thread_id: "thr_1",
  title: "¿Nos conviene presentarnos?",
  created_at: "2026-12-21T10:00:00Z",
  updated_at: "2026-12-21T10:00:00Z",
  run_count: 1,
  last_status: "DONE",
  licitacion_ids: [],
  first_message: null,
  ...cambios,
});

describe("conversaciones", () => {
  it("el título sale de la licitación, o de la primera pregunta; nunca del id", () => {
    expect(tituloConversacion(thread({ licitacion_ids: [doc.doc_id] }), docs)).toBe("Desarrollo de software, Ministerio del Interior");
    expect(tituloConversacion(thread({}), docs)).toBe("¿Nos conviene presentarnos?");
    expect(tituloConversacion(thread({ title: "Smoke 2", first_message: "¿Qué garantía exige?" }), docs)).toBe("¿Qué garantía exige?");
    expect(tituloConversacion(thread({ title: null }), docs)).toBe("Consulta sin título");
  });

  it("debajo: número de proceso, Normativa o N licitaciones", () => {
    expect(subtituloConversacion(thread({ licitacion_ids: [doc.doc_id] }), docs)).toBe("81-0014-LPU25");
    expect(subtituloConversacion(thread({}), docs)).toBe("Normativa");
    expect(subtituloConversacion(thread({ licitacion_ids: ["a", "b"] }), docs)).toBe("2 licitaciones");
  });

  it("mapea los estados como pide el diseño", () => {
    expect(ESTADO_RUN.RUNNING.texto).toBe("Analizando");
    expect(ESTADO_RUN.PENDING.texto).toBe("Analizando");
    expect(ESTADO_RUN.AWAITING_APPROVAL.texto).toBe("Espera aprobación");
    expect(ESTADO_RUN.DONE.texto).toBe("Respondida");
    expect(ESTADO_RUN.REJECTED.texto).toBe("Rechazada");
  });

  it("agrupa por Hoy, Esta semana y Anteriores", () => {
    const ahora = new Date(2026, 11, 21, 15);
    const grupos = agruparPorFecha(
      [
        thread({ thread_id: "a", updated_at: new Date(2026, 11, 21, 9).toISOString() }),
        thread({ thread_id: "b", updated_at: new Date(2026, 11, 18, 9).toISOString() }),
        thread({ thread_id: "c", updated_at: new Date(2026, 10, 1).toISOString() }),
      ],
      ahora,
    );
    expect(grupos.map(([g, l]) => [g, l.map((t) => t.thread_id)])).toEqual([
      ["Hoy", ["a"]],
      ["Esta semana", ["b"]],
      ["Anteriores", ["c"]],
    ]);
  });
});

describe("etiquetas", () => {
  it("citas cortas como en el diseño", () => {
    expect(etiquetaCita(doc.doc_id, 14, docs)).toBe("Pliego MI p.14");
    expect(etiquetaCita(doc.doc_id, 8, docs, doc.doc_id)).toBe("p.8");
    expect(etiquetaCita("compendio-onc-2023", 512, docs)).toBe("Compendio p.512");
    expect(nombreDocumento(undefined, "compendio-onc-2023")).toBe("Compendio ONC 2023");
  });

  it("herramientas y montos", () => {
    expect(resumenHerramientas(["buscar_en_pliegos", "buscar_en_normativa", "dias_hasta"])).toBe("2 búsquedas, 1 cálculo");
    expect(usd(0.031)).toBe("USD 0,031");
    expect(usd(0.45)).toBe("USD 0,45");
  });
});
