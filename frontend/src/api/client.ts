// Cliente HTTP de /api/v1. Convierte los errores problem+json en ApiError con el request_id,
// para que la UI muestre algo útil ("buscá este id en los logs") y nunca un traceback.
import type {
  DocumentOut,
  HealthOut,
  PageOut,
  Problem,
  RunAccepted,
  RunOut,
  ThreadOut,
} from "./types";

export const API_BASE = (import.meta.env.VITE_API_BASE_URL ?? "/api/v1").replace(/\/$/, "");

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly requestId: string | null;

  constructor(status: number, code: string, message: string, requestId: string | null = null) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.requestId = requestId;
  }
}

/** Arma el ApiError a partir de la respuesta, sea problem+json o no. */
export async function errorDesde(r: Response): Promise<ApiError> {
  const requestId = r.headers.get("X-Request-ID");
  try {
    const p = (await r.json()) as Partial<Problem>;
    const detalle = p.errors?.length ? p.errors.map((e) => e.msg).join(" · ") : p.detail;
    return new ApiError(r.status, p.code ?? "http_error", detalle || p.title || `HTTP ${r.status}`, p.request_id ?? requestId);
  } catch {
    return new ApiError(r.status, "http_error", `HTTP ${r.status} ${r.statusText}`, requestId);
  }
}

// crypto.randomUUID solo existe en contextos seguros (https o localhost).
export function claveIdempotencia(): string {
  return globalThis.crypto?.randomUUID?.() ?? `${Date.now()}-${Math.random().toString(36).slice(2, 12)}`;
}

type Init = Omit<RequestInit, "headers"> & { headers?: Record<string, string> };

async function pedir<T>(ruta: string, init: Init = {}): Promise<T> {
  let r: Response;
  try {
    r = await fetch(`${API_BASE}${ruta}`, {
      ...init,
      headers: { Accept: "application/json", ...(init.body ? { "Content-Type": "application/json" } : {}), ...init.headers },
    });
  } catch {
    throw new ApiError(0, "network_error", "No se pudo conectar con la API.");
  }
  if (!r.ok) throw await errorDesde(r);
  return (await r.json()) as T;
}

export const api = {
  health: () => pedir<HealthOut>("/health"),
  threads: () => pedir<{ items: ThreadOut[] }>("/threads").then((r) => r.items),
  crearThread: (title: string | null) =>
    pedir<ThreadOut>("/threads", { method: "POST", body: JSON.stringify({ title }) }),
  runsDe: (threadId: string) => pedir<{ items: RunOut[] }>(`/threads/${threadId}/runs`).then((r) => r.items),
  run: (runId: string) => pedir<RunOut>(`/runs/${runId}`),
  crearRun: (
    threadId: string,
    body: { message: string; licitacion_id?: string; as_of_date?: string },
    idempotencyKey: string,
  ) =>
    pedir<RunAccepted>(`/threads/${threadId}/runs`, {
      method: "POST",
      body: JSON.stringify(body),
      // El compositor genera la clave una vez por pregunta: si la red falla y el usuario
      // reintenta, la API devuelve el MISMO run en lugar de encolar otro.
      headers: { "Idempotency-Key": idempotencyKey },
    }),
  aprobar: (
    runId: string,
    approvalKey: string,
    body: { approved: boolean; approver: string; comment?: string; responsable?: string },
  ) =>
    // La key viaja solo en este header: no se guarda en ningún lado (ADR 0004).
    pedir<RunOut>(`/runs/${runId}/approval`, {
      method: "POST",
      body: JSON.stringify(body),
      headers: { "X-Approval-Key": approvalKey },
    }),
  cancelar: (runId: string) => pedir<RunOut>(`/runs/${runId}/cancel`, { method: "POST" }),
  documentos: () => pedir<{ items: DocumentOut[] }>("/documents").then((r) => r.items),
  pagina: (docId: string, page: number, highlight?: string) =>
    pedir<PageOut>(
      `/documents/${encodeURIComponent(docId)}/pages/${page}` +
        (highlight ? `?highlight=${encodeURIComponent(highlight.slice(0, 500))}` : ""),
    ),
};
