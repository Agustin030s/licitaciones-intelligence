import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { InformeElegibilidad, PendingAction, RunOut } from "../api/types";
import { ApprovalCard, ApprovalResult } from "../components/ApprovalCard";
import { Contexto, type ContextoApp } from "../components/contexto";
import { Dictamen } from "../components/Dictamen";
import { SourceViewer } from "../components/SourceViewer";

afterEach(() => vi.unstubAllGlobals());

const informe: InformeElegibilidad = {
  licitacion_id: "pliego-a",
  recomendacion: "PRESENTARSE_CON_RIESGOS",
  puntaje: 72,
  evaluaciones: [
    { requisito: "Antecedentes nacionales", categoria: "experiencia", excluyente: true, estado: "no_cumple", evidencia: "2 proyectos provinciales", brecha: "Faltan antecedentes nacionales", cita: { doc_id: "pliego-a", page: 14, texto: "dos certificados" } },
    { requisito: "Mantenimiento de oferta", categoria: "plazo", excluyente: true, estado: "cumple", evidencia: "Compromiso estándar", brecha: null, cita: null },
    { requisito: "Equipo certificado", categoria: "tecnico", excluyente: false, estado: "sin_datos", evidencia: "Sin certificaciones", brecha: null, cita: null },
  ],
  brechas: [],
  riesgos: [],
  fecha_referencia: "2025-08-05",
  proceso_cerrado: false,
  avisos: [],
};

const run = (cambios: Partial<RunOut> = {}): RunOut =>
  ({
    run_id: "r1",
    thread_id: "t1",
    status: "DONE",
    message: "¿Nos conviene?",
    licitacion_id: "pliego-a",
    as_of_date: "2025-08-05",
    created_at: "",
    updated_at: "",
    started_at: null,
    finished_at: null,
    final_answer: "No cumplimos antecedentes [pliego-a p.14]. <img src=x onerror=alert(1)>",
    result: { eligibility: informe, validation: { passed: true, scores: {}, issues: [] }, calculations: [] } as unknown as RunOut["result"],
    error: null,
    usage: { input_tokens: 0, output_tokens: 0, cost_usd: 0.031, llm_calls: 7 },
    pending_action: null,
    approvals: [],
    estimated_cost_usd: null,
    trace_id: "abc123",
    ...cambios,
  }) as RunOut;

function conContexto(ui: ReactNode, ctx: Partial<ContextoApp> = {}) {
  const valor: ContextoApp = { docs: new Map(), citaAbierta: null, abrirCita: vi.fn(), ...ctx };
  return { ...render(<Contexto.Provider value={valor}>{ui}</Contexto.Provider>), ctx: valor };
}

describe("Dictamen", () => {
  it("veredicto, puntaje, tabla, chips y pie", () => {
    const r = run();
    const { ctx, container } = conContexto(<Dictamen run={r} texto={r.final_answer} enVivo={false} activo={false} />);
    expect(screen.getByText("Presentarse con riesgos")).toBeInTheDocument();
    expect(screen.getByRole("meter", { name: "Puntaje de elegibilidad" })).toHaveAttribute("aria-valuenow", "72");
    for (const e of ["No cumple", "Cumple", "Sin datos"]) expect(screen.getByText(e)).toBeInTheDocument();
    expect(screen.getByText("Validada por reglas y juez")).toBeInTheDocument();
    expect(screen.getByText("7 llamadas al modelo")).toBeInTheDocument();
    expect(screen.getByText("USD 0,031")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /Ver traza en Phoenix/ })).toHaveAttribute("href", expect.stringContaining("abc123"));
    // El trace_id se ve en el pie, para cruzar la respuesta con Phoenix y con los logs.
    expect(screen.getByText("abc123").tagName).toBe("CODE");
    // El texto del LLM no se interpreta como HTML.
    expect(container.querySelector("img")).toBeNull();
    // La cita del texto y la de la tabla abren la misma página.
    const chips = screen.getAllByRole("button", { name: /p\.14/ });
    expect(chips).toHaveLength(2);
    fireEvent.click(chips[1]);
    expect(ctx.abrirCita).toHaveBeenCalledWith(r, "pliego-a#14");
  });

  it("un título seguido de viñetas: párrafo y lista", () => {
    const r = run({ final_answer: "Requisitos que no cumplimos:\n- **Certificaciones:** faltan 3\n- Clientes: faltan 5" });
    const { container } = conContexto(<Dictamen run={r} texto={r.final_answer} enVivo={false} activo={false} />);
    expect(container.querySelectorAll("article ul li")).toHaveLength(2);
    expect(container.querySelector("article ul li strong")?.textContent).toBe("Certificaciones:");
  });

  it("sin elegibilidad: solo el resumen y el pie", () => {
    const r = run({ result: { eligibility: null, validation: { passed: true, scores: {}, issues: [] } } as unknown as RunOut["result"], final_answer: "El plazo es de 60 días." });
    conContexto(<Dictamen run={r} texto={r.final_answer} enVivo={false} activo={false} />);
    expect(screen.queryByRole("meter")).toBeNull();
    expect(screen.queryByRole("table")).toBeNull();
    expect(screen.getByText("El plazo es de 60 días.")).toBeInTheDocument();
  });

  it("muestra el trace_id mientras el run está en curso", () => {
    const r = run({ status: "RUNNING", final_answer: null, result: null });
    conContexto(<Dictamen run={r} texto="" enVivo activo />);
    expect(screen.getByText("abc123")).toBeInTheDocument();
  });

  it("marca con el resaltador la cita abierta", () => {
    const r = run();
    conContexto(<Dictamen run={r} texto={r.final_answer} enVivo={false} activo={false} />, { citaAbierta: { run: r, clave: "pliego-a#14" } });
    for (const chip of screen.getAllByRole("button", { name: /p\.14/ })) expect(chip).toHaveAttribute("aria-pressed", "true");
  });
});

describe("ApprovalCard", () => {
  const pendiente: PendingAction = { fase: "accion", motivo: "Registrar", accion: null, costo_estimado_usd: 0.079, umbral_usd: 0.05, resumen: "" };

  it("manda la key solo en el header, no la guarda y la borra después", async () => {
    const fetchFalso = vi.fn(async () => new Response(JSON.stringify({ run_id: "r1", status: "PENDING" }), { status: 200 }));
    vi.stubGlobal("fetch", fetchFalso);
    const setItem = vi.spyOn(Storage.prototype, "setItem");
    const onDecidido = vi.fn();
    conContexto(<ApprovalCard runId="r1" pendiente={pendiente} onDecidido={onDecidido} />);
    expect(screen.getByText("¿Registrar esta licitación como oportunidad comercial?")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Quién aprueba"), { target: { value: "qa.bot" } });
    fireEvent.change(screen.getByLabelText("Key de aprobación"), { target: { value: "secreta" } });
    fireEvent.click(screen.getByRole("button", { name: "Aprobar y registrar" }));
    await waitFor(() => expect(onDecidido).toHaveBeenCalled());
    const [url, init] = fetchFalso.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe("/api/v1/runs/r1/approval");
    expect((init.headers as Record<string, string>)["X-Approval-Key"]).toBe("secreta");
    expect(String(init.body)).not.toContain("secreta");
    expect(setItem).not.toHaveBeenCalled();
    expect(screen.getByLabelText("Key de aprobación")).toHaveValue("");
  });

  it("después de decidir muestra Registrada o Rechazada", () => {
    const base = { approver: "qa.bot", comment: null, responsable: null, decided_at: "2026-12-21T10:00:00Z" };
    const { rerender } = render(<ApprovalResult decision={{ ...base, approved: true, fase: "accion" }} />);
    expect(screen.getByText("Registrada")).toBeInTheDocument();
    rerender(<ApprovalResult decision={{ ...base, approved: false, fase: "accion" }} />);
    expect(screen.getByText("Rechazada")).toBeInTheDocument();
  });
});

describe("SourceViewer", () => {
  it("estado vacío con una instrucción clara", () => {
    conContexto(<SourceViewer />);
    expect(screen.getByText(/Hacé clic en una cita de la respuesta para ver la página del documento/)).toBeInTheDocument();
  });

  it("pestañas de las citas y la hoja con el fragmento resaltado", async () => {
    const pagina = { doc_id: "pliego-a", page: 14, text: "Artículo 7. Requisitos\n\na) Presentar al menos dos certificados de conformidad.", highlight: null, pdf_url: "/api/v1/documents/pliego-a/pdf#page=14", documento_gde: "PLIEG-2025-1-APN-X#MI", total_pages: 31 };
    vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify(pagina), { status: 200 })));
    const r = run();
    const { container } = conContexto(<SourceViewer />, { citaAbierta: { run: r, clave: "pliego-a#14" } });
    expect(screen.getByRole("tab", { selected: true })).toHaveTextContent("p.14");
    expect(await screen.findByText("PLIEG-2025-1-APN-X#MI")).toBeInTheDocument();
    expect(container.querySelector("mark")?.textContent).toBe("dos certificados");
    expect(screen.getByText("Fragmento citado como motivo del «No cumple» en el dictamen")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Abrir PDF original" })).toBeInTheDocument();
  });
});
