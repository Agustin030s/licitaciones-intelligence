// Cómo se MUESTRA lo que la API ya decidió: etiquetas, fechas, montos y agrupaciones.
// Nada acá evalúa requisitos ni calcula nada del negocio.
import type { DocumentOut, ErrorInfo, RunOut, RunStatus, ThreadOut } from "../api/types";

// --- estados ---------------------------------------------------------------------------------
export type TonoEstado = "ok" | "espera" | "mal" | "neutro";

export const ESTADO_RUN: Record<RunStatus, { texto: string; tono: TonoEstado }> = {
  PENDING: { texto: "Analizando", tono: "espera" },
  RUNNING: { texto: "Analizando", tono: "espera" },
  AWAITING_APPROVAL: { texto: "Espera aprobación", tono: "espera" },
  DONE: { texto: "Respondida", tono: "ok" },
  FAILED: { texto: "Falló", tono: "mal" },
  REJECTED: { texto: "Rechazada", tono: "neutro" },
  CANCELLED: { texto: "Cancelada", tono: "neutro" },
};

// --- números y fechas (es-AR) ----------------------------------------------------------------
const NUM = new Intl.NumberFormat("es-AR", { maximumFractionDigits: 1, minimumFractionDigits: 1 });

export function segundos(ms: number): string {
  return `${NUM.format(ms / 1000)} s`;
}

export function usd(valor: number | null | undefined): string {
  if (valor == null) return "USD —";
  const decimales = valor < 0.1 ? 3 : 2;
  return `USD ${valor.toLocaleString("es-AR", { minimumFractionDigits: decimales, maximumFractionDigits: decimales })}`;
}

/** "2025-08-05" -> Date local (sin corrimiento por zona horaria). */
export function fechaLocal(iso: string): Date {
  const [a, m, d] = iso.slice(0, 10).split("-").map(Number);
  return new Date(a, m - 1, d);
}

export function hoyIso(): string {
  const h = new Date();
  return `${h.getFullYear()}-${String(h.getMonth() + 1).padStart(2, "0")}-${String(h.getDate()).padStart(2, "0")}`;
}

export function fechaLarga(iso: string, conAnio = true): string {
  return fechaLocal(iso).toLocaleDateString("es-AR", { day: "numeric", month: "long", ...(conAnio ? { year: "numeric" } : {}) });
}

export function fechaCorta(iso: string): string {
  return fechaLocal(iso).toLocaleDateString("es-AR", { day: "2-digit", month: "2-digit", year: "numeric" });
}

/** Diferencia en días corridos entre dos fechas ISO (solo para mostrar "en N días"). */
export function diasEntre(desde: string, hasta: string): number {
  return Math.round((fechaLocal(hasta).getTime() - fechaLocal(desde).getTime()) / 86_400_000);
}

// --- documentos y citas ------------------------------------------------------------------------
/** Sigla corta del documento: la del número GDE ("...#MI" -> "MI"), o la primera palabra del id. */
function sigla(doc: DocumentOut | undefined, docId: string): string {
  const gde = doc?.documento_gde?.split("#")[1];
  if (gde) return gde;
  const primera = docId.split("-")[0];
  return primera.charAt(0).toUpperCase() + primera.slice(1);
}

/** "Pliego MI p.14", "Compendio p.512" o, si es el pliego del caso, solo "p.14". */
export function etiquetaCita(docId: string, page: number, docs: Map<string, DocumentOut>, propio?: string | null): string {
  if (propio && docId === propio) return `p.${page}`;
  const doc = docs.get(docId);
  if (doc?.doc_type === "pliego" || docId.startsWith("pliego-")) return `Pliego ${sigla(doc, docId)} p.${page}`;
  return `${sigla(doc, docId)} p.${page}`;
}

/** Nombre legible de un documento sin título: "compendio-onc-2023" -> "Compendio ONC 2023". */
export function nombreDocumento(doc: DocumentOut | undefined, docId: string): string {
  if (doc?.title) return doc.title;
  return docId
    .split("-")
    .map((p, i) => (/^[a-z]{2,3}$/.test(p) && i > 0 ? p.toUpperCase() : i === 0 ? p.charAt(0).toUpperCase() + p.slice(1) : p))
    .join(" ");
}

// --- conversaciones ------------------------------------------------------------------------------
export function tituloConversacion(t: ThreadOut, docs: Map<string, DocumentOut>): string {
  if (t.licitacion_ids.length === 1) {
    const doc = docs.get(t.licitacion_ids[0]);
    if (doc?.titulo_corto) return doc.titulo_corto;
  }
  return t.first_message?.trim() || t.title?.trim() || "Consulta sin título";
}

export function subtituloConversacion(t: ThreadOut, docs: Map<string, DocumentOut>): string {
  const n = t.licitacion_ids.length;
  if (n === 0) return "Normativa";
  if (n > 1) return `${n} licitaciones`;
  return docs.get(t.licitacion_ids[0])?.numero_proceso ?? "1 licitación";
}

export type GrupoFecha = "Hoy" | "Esta semana" | "Anteriores";

export function agruparPorFecha(threads: ThreadOut[], ahora = new Date()): [GrupoFecha, ThreadOut[]][] {
  const inicioHoy = new Date(ahora.getFullYear(), ahora.getMonth(), ahora.getDate()).getTime();
  const inicioSemana = inicioHoy - 6 * 86_400_000;
  const grupos: Record<GrupoFecha, ThreadOut[]> = { Hoy: [], "Esta semana": [], Anteriores: [] };
  for (const t of threads) {
    const ts = new Date(t.updated_at).getTime();
    grupos[ts >= inicioHoy ? "Hoy" : ts >= inicioSemana ? "Esta semana" : "Anteriores"].push(t);
  }
  return (Object.keys(grupos) as GrupoFecha[]).filter((g) => grupos[g].length).map((g) => [g, grupos[g]]);
}

// --- agentes y herramientas ------------------------------------------------------------------------
export const NOMBRE_AGENTE: Record<string, string> = {
  supervisor: "Supervisor",
  research: "Investigador",
  requirements: "Requisitos",
  eligibility: "Elegibilidad",
  synthesizer: "Síntesis",
  validation: "Validación",
  cost_control: "Control de costo",
  hitl: "Aprobación",
};

const TIPO_HERRAMIENTA: Record<string, [string, string]> = {
  buscar_en_pliegos: ["búsqueda", "búsquedas"],
  buscar_en_normativa: ["búsqueda", "búsquedas"],
  buscar_referencia_exacta: ["búsqueda", "búsquedas"],
  leer_pagina: ["lectura", "lecturas"],
  calcular_garantia: ["cálculo", "cálculos"],
  dias_hasta: ["cálculo", "cálculos"],
  comparar_experiencia: ["cálculo", "cálculos"],
  cargar_perfil_empresa: ["consulta al perfil", "consultas al perfil"],
  registrar_oportunidad: ["registro", "registros"],
};

/** ["buscar_en_pliegos", "buscar_en_pliegos", "dias_hasta"] -> "2 búsquedas, 1 cálculo". */
export function resumenHerramientas(tools: string[]): string {
  const cuenta = new Map<string, [number, [string, string]]>();
  for (const t of tools) {
    const tipo = TIPO_HERRAMIENTA[t] ?? ["herramienta", "herramientas"];
    const actual = cuenta.get(tipo[1]);
    cuenta.set(tipo[1], [(actual?.[0] ?? 0) + 1, tipo]);
  }
  return [...cuenta.values()].map(([n, [uno, varios]]) => `${n} ${n === 1 ? uno : varios}`).join(", ");
}

// --- errores en lenguaje claro ----------------------------------------------------------------------
const ERRORES: Record<string, string> = {
  vector_store_error: "No se pudo consultar la base de documentos indexados.",
  embedding_error: "No se pudo procesar la búsqueda semántica (servicio de embeddings).",
  llm_error: "El modelo de lenguaje no respondió.",
  external_service_error: "Un servicio externo no respondió.",
  config_error: "Falta configuración en el servidor (por ejemplo, una API key).",
  storage_error: "No se pudo guardar el progreso del análisis.",
  run_timeout: "El análisis tardó demasiado y se cortó.",
};

export function errorClaro(e: ErrorInfo | null | undefined): string {
  if (!e) return "El análisis se interrumpió por un error inesperado.";
  return ERRORES[e.type] ?? "El análisis se interrumpió por un error inesperado.";
}

export function ultimoRunCon(runs: RunOut[] | null, licitacionId: string): RunOut | undefined {
  return [...(runs ?? [])].reverse().find((r) => r.licitacion_id === licitacionId || r.result?.licitacion_id === licitacionId);
}
