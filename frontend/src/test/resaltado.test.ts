import { describe, expect, it } from "vitest";
import { normalizar, parrafos, ubicarCita } from "../lib/resaltado";

const PAGINA =
  "Artículo 7. Requisitos técnicos\n\na) Antecedentes comprobables en el desarrollo e implemen-\ntación de sistemas de gestión para  organismos\nde la Administración Pública Nacional, con una antigüedad no mayor a cinco (5) años.\n\nb) Nómina del equipo de trabajo propuesto.";

describe("normalizar", () => {
  it("une guiones de corte, colapsa espacios y quita acentos", () => {
    expect(normalizar("implemen-\n  tación  de\nsistemas").texto).toBe("implementacion de sistemas");
  });
});

describe("ubicarCita", () => {
  it("encuentra la cita aunque el PDF la corte en varias líneas", () => {
    const u = ubicarCita(PAGINA, ["desarrollo e implementación de sistemas de gestión para organismos de la Administración Pública Nacional"])!;
    expect(u.exacta).toBe(true);
    const marcado = PAGINA.slice(u.rangos[0].inicio, u.rangos[0].fin);
    expect(marcado.startsWith("desarrollo e implemen-\ntación")).toBe(true);
    expect(marcado.endsWith("Pública Nacional")).toBe(true);
  });

  it("si no está literal, marca el párrafo más parecido y lo indica", () => {
    const u = ubicarCita(PAGINA, ["antecedentes en sistemas de gestión para la Administración Pública Nacional de cinco años"])!;
    expect(u.exacta).toBe(false);
    expect(PAGINA.slice(u.rangos[0].inicio, u.rangos[0].fin)).toMatch(/^a\) Antecedentes/);
  });

  it("no marca nada si no hay parecido", () => {
    expect(ubicarCita(PAGINA, ["garantía de cumplimiento del contrato"])).toBeNull();
  });
});

describe("parrafos", () => {
  it("separa por líneas en blanco", () => {
    expect(parrafos(PAGINA)).toHaveLength(3);
  });
});
