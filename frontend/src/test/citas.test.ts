import { describe, expect, it } from "vitest";
import { citasDelRun, fragmentosCitados, motivoCita, partirCitas } from "../lib/citas";
import type { RunResult } from "../api/types";

describe("partirCitas", () => {
  it("reconoce citas a páginas y al portal", () => {
    const t = partirCitas("Garantía 5% [pliego-inpi-2026-101-0006 p.5]; apertura 2026-09-03 [COMPR.AR 101-0006-LPR26 (metadata.csv)].");
    expect(t.map((x) => x.tipo)).toEqual(["texto", "cita", "texto", "portal", "texto"]);
    expect(t[1]).toMatchObject({ docId: "pliego-inpi-2026-101-0006", page: 5 });
    expect(t[3]).toMatchObject({ proceso: "101-0006-LPR26" });
  });

  it("no inventa citas con corchetes comunes", () => {
    expect(partirCitas("[nota] y [Pliego p.3]").every((x) => x.tipo === "texto")).toBe(true);
  });
});

describe("fragmentosCitados", () => {
  it("encuentra el texto literal citado en cualquier parte del resultado", () => {
    const resultado = {
      requirements: { citas: [{ doc_id: "d1", page: 3, texto: "cinco por ciento" }] },
      eligibility: { evaluaciones: [{ cita: { doc_id: "d1", page: 3, texto: "cinco por ciento" } }, { cita: { doc_id: "d1", page: 4, texto: "otra" } }] },
    };
    expect(fragmentosCitados(resultado, "d1", 3)).toEqual(["cinco por ciento"]);
  });
});

describe("citasDelRun y motivoCita", () => {
  const resultado = {
    eligibility: {
      evaluaciones: [
        { requisito: "Antecedentes", estado: "no_cumple", cita: { doc_id: "pliego-a", page: 14, texto: "dos certificados" } },
        { requisito: "Mantenimiento", estado: "cumple", cita: { doc_id: "pliego-a", page: 8, texto: "60 días" } },
      ],
    },
  } as unknown as RunResult;

  it("primero las citas del texto, después las de la tabla, sin repetir", () => {
    const citas = citasDelRun("Falta antecedentes [pliego-a p.14] y apertura [COMPR.AR 81-0014-LPU25 (metadata.csv)].", resultado);
    expect(citas.map((c) => c.clave)).toEqual(["pliego-a#14", "portal#81-0014-LPU25", "pliego-a#8"]);
  });

  it("explica por qué se citó cada página", () => {
    expect(motivoCita(resultado, "pliego-a", 14)).toBe("Fragmento citado como motivo del «No cumple» en el dictamen");
    expect(motivoCita(resultado, "pliego-a", 8)).toContain("evidencia de «Mantenimiento»");
    expect(motivoCita(resultado, "pliego-a", 3)).toBe("Página citada en el resumen de la respuesta");
  });
});
