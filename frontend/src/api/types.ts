// Espejo de los esquemas Pydantic de la API (backend/app/schemas y backend/domain). Solo tipos:
// el frontend no tiene lógica de negocio, muestra lo que la API ya calculó.

export type RunStatus = "PENDING" | "RUNNING" | "AWAITING_APPROVAL" | "DONE" | "FAILED" | "REJECTED" | "CANCELLED";

export const TERMINALES: ReadonlySet<RunStatus> = new Set(["DONE", "FAILED", "REJECTED", "CANCELLED"]);

export interface Problem {
  type: string;
  title: string;
  status: number;
  detail?: string | null;
  code: string;
  request_id?: string | null;
  errors?: { loc: (string | number)[]; msg: string; type: string }[] | null;
}

export interface ThreadOut {
  thread_id: string;
  title: string | null;
  created_at: string;
  updated_at: string;
  run_count: number;
  last_status: RunStatus | null;
  licitacion_ids: string[];
  first_message: string | null;
}

export interface Usage {
  input_tokens: number;
  output_tokens: number;
  cost_usd: number;
  llm_calls: number;
}

export interface ErrorInfo {
  type: string;
  message: string;
}

export interface ApprovalDecision {
  approved: boolean;
  approver: string;
  comment: string | null;
  fase: "presupuesto" | "accion" | null;
  responsable: string | null;
  decided_at: string;
}

export interface PendingAction {
  fase: "presupuesto" | "accion" | string;
  motivo: string;
  accion: { licitacion_id: string; recomendacion: string; puntaje: number | null; motivo: string } | null;
  costo_estimado_usd: number | null;
  umbral_usd: number | null;
  resumen: string;
  interrupt_id?: string;
}

export interface Cita {
  doc_id: string;
  page: number;
  texto: string;
}

export type EstadoRequisito = "cumple" | "no_cumple" | "sin_datos";
export type Recomendacion = "PRESENTARSE" | "PRESENTARSE_CON_RIESGOS" | "NO_PRESENTARSE";

export interface EvaluacionRequisito {
  requisito: string;
  categoria: string;
  excluyente: boolean;
  estado: EstadoRequisito;
  evidencia: string;
  brecha: string | null;
  cita: Cita | null;
}

export interface InformeElegibilidad {
  licitacion_id: string;
  recomendacion: Recomendacion;
  puntaje: number;
  evaluaciones: EvaluacionRequisito[];
  brechas: string[];
  riesgos: string[];
  fecha_referencia: string | null;
  proceso_cerrado: boolean;
  avisos: string[];
}

export interface DatoPortal {
  campo: "fecha_apertura" | "monto_estimado_ars" | "monto_adjudicado";
  valor: string;
  numero_proceso: string;
}

export interface Calculo {
  nombre: string;
  valor: number;
  unidad: string;
  formula: string;
}

export interface RunResult {
  licitacion_id: string | null;
  requirements: ({ datos_portal?: DatoPortal[] } & Record<string, unknown>) | null;
  eligibility: InformeElegibilidad | null;
  calculations: Calculo[];
  sources: string[];
  validation: { passed: boolean; scores: Record<string, number>; issues: string[] };
  agents: string[];
  warnings: string[];
  out_of_scope: boolean;
  executed_action: Record<string, unknown> | null;
  rejected: boolean;
}

export interface RunOut {
  run_id: string;
  thread_id: string;
  status: RunStatus;
  message: string;
  licitacion_id: string | null;
  as_of_date: string | null;
  created_at: string;
  updated_at: string;
  started_at: string | null;
  finished_at: string | null;
  final_answer: string | null;
  result: RunResult | null;
  error: ErrorInfo | null;
  usage: Usage;
  pending_action: PendingAction | null;
  approvals: ApprovalDecision[];
  estimated_cost_usd: number | null;
  trace_id: string | null;
}

export interface RunAccepted {
  run_id: string;
  thread_id: string;
  status: RunStatus;
}

export interface DocumentOut {
  doc_id: string;
  doc_type: "pliego" | "normativa";
  title: string | null;
  pages: number;
  organismo: string | null;
  numero_proceso: string | null;
  objeto: string | null;
  titulo_corto: string | null;
  fecha_apertura: string | null;
  documento_gde: string | null;
  has_pdf: boolean;
}

export interface PageOut {
  doc_id: string;
  page: number;
  text: string;
  highlight: string | null;
  pdf_url: string | null;
  documento_gde: string | null;
  total_pages: number | null;
}

export interface HealthOut {
  status: "ok" | "degraded" | "down";
  version: string;
  components: Record<string, { status: string; detail?: string | null }>;
}

// --- eventos SSE (backend/domain/runs.py) -------------------------------------------------------
interface Base {
  run_id: string;
  ts: string;
  id?: string | null;
}

export type RunEvent =
  | (Base & { type: "run.started"; thread_id: string; resumed: boolean })
  | (Base & { type: "agent.started"; agent: string; instruction?: string | null })
  | (Base & { type: "agent.finished"; agent: string; duration_ms: number; summary: string })
  | (Base & { type: "tool.called"; agent: string; tool: string; args: Record<string, unknown> })
  | (Base & { type: "tool.result"; agent: string; tool: string; ok: boolean; summary: string; duration_ms?: number | null })
  | (Base & { type: "token"; text: string })
  | (Base & { type: "citation"; doc_id: string; page: number; snippet: string })
  | (Base & {
      type: "hitl.required";
      action: string;
      reason: string;
      estimated_cost_usd: number | null;
      payload: Record<string, unknown>;
    })
  | (Base & { type: "run.completed"; status: RunStatus; final_answer: string | null; usage: Usage })
  | (Base & { type: "run.failed"; error: ErrorInfo });
