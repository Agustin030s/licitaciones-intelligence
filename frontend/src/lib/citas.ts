// Presentación de la respuesta: separa el texto en tramos y reconoce las citas que la API ya
// validó. No interpreta nada: solo encuentra `[doc_id p.N]` y `[COMPR.AR proceso (metadata.csv)]`.
import type { RunResult } from "../api/types";

export type Tramo =
  | { tipo: "texto"; texto: string }
  | { tipo: "cita"; docId: string; page: number; texto: string }
  | { tipo: "portal"; proceso: string; texto: string };

// Mismo patrón de doc_id que backend/domain/licitacion.py (DOC_ID_PATTERN).
const CITA = /\[([a-z0-9][a-z0-9_-]{1,79}) p\.(\d+)\]|\[COMPR\.AR (\S+) \(metadata\.csv\)\]/g;

export function partirCitas(texto: string): Tramo[] {
  const tramos: Tramo[] = [];
  let desde = 0;
  for (const m of texto.matchAll(CITA)) {
    const i = m.index ?? 0;
    if (i > desde) tramos.push({ tipo: "texto", texto: texto.slice(desde, i) });
    if (m[1]) tramos.push({ tipo: "cita", docId: m[1], page: Number(m[2]), texto: m[0] });
    else tramos.push({ tipo: "portal", proceso: m[3], texto: m[0] });
    desde = i + m[0].length;
  }
  if (desde < texto.length) tramos.push({ tipo: "texto", texto: texto.slice(desde) });
  return tramos;
}

/**
 * Fragmentos literales que los agentes citaron de esa página (`{doc_id, page, texto}` en
 * cualquier parte del resultado). Sirven para resaltar en el visor el texto exacto.
 */
export function fragmentosCitados(resultado: unknown, docId: string, page: number): string[] {
  const vistos = new Set<string>();
  const recorrer = (v: unknown): void => {
    if (Array.isArray(v)) v.forEach(recorrer);
    else if (v && typeof v === "object") {
      const o = v as Record<string, unknown>;
      if (o.doc_id === docId && o.page === page && typeof o.texto === "string" && o.texto.trim()) {
        vistos.add(o.texto.trim());
      }
      Object.values(o).forEach(recorrer);
    }
  };
  recorrer(resultado);
  return [...vistos];
}

export const ROTULO_PORTAL: Record<string, string> = {
  fecha_apertura: "Fecha y hora acto de apertura",
  monto_estimado_ars: "Monto estimado (ARS)",
  monto_adjudicado: "Monto adjudicado (referencia histórica)",
};

export function datosPortal(resultado: RunResult | null, proceso: string) {
  return (resultado?.requirements?.datos_portal ?? []).filter((d) => d.numero_proceso === proceso);
}

// --- citas de una respuesta (pestañas del visor) --------------------------------------------------
export type CitaRef =
  | { clave: string; tipo: "cita"; docId: string; page: number }
  | { clave: string; tipo: "portal"; proceso: string };

export const claveCita = (docId: string, page: number) => `${docId}#${page}`;
export const clavePortal = (proceso: string) => `portal#${proceso}`;

/** Todas las citas de un run en orden de aparición: primero el texto, después la tabla. */
export function citasDelRun(finalAnswer: string | null, resultado: RunResult | null): CitaRef[] {
  const vistas = new Map<string, CitaRef>();
  for (const t of partirCitas(finalAnswer ?? "")) {
    if (t.tipo === "cita") vistas.set(claveCita(t.docId, t.page), { clave: claveCita(t.docId, t.page), tipo: "cita", docId: t.docId, page: t.page });
    if (t.tipo === "portal") vistas.set(clavePortal(t.proceso), { clave: clavePortal(t.proceso), tipo: "portal", proceso: t.proceso });
  }
  for (const e of resultado?.eligibility?.evaluaciones ?? []) {
    if (!e.cita) continue;
    const clave = claveCita(e.cita.doc_id, e.cita.page);
    if (!vistas.has(clave)) vistas.set(clave, { clave, tipo: "cita", docId: e.cita.doc_id, page: e.cita.page });
  }
  return [...vistas.values()];
}

/** Por qué se citó esa página: la leyenda que va encima de la hoja. */
export function motivoCita(resultado: RunResult | null, docId: string, page: number): string {
  const evaluacion = (resultado?.eligibility?.evaluaciones ?? []).find((e) => e.cita?.doc_id === docId && e.cita.page === page);
  if (evaluacion?.estado === "no_cumple") return "Fragmento citado como motivo del «No cumple» en el dictamen";
  if (evaluacion?.estado === "cumple") return `Fragmento citado como evidencia de «${evaluacion.requisito}»`;
  if (evaluacion) return `Fragmento citado para el requisito «${evaluacion.requisito}», sin datos suficientes`;
  if (fragmentosCitados(resultado?.requirements, docId, page).length) return "Fragmento del pliego del que se extrajo un requisito";
  return "Página citada en el resumen de la respuesta";
}
