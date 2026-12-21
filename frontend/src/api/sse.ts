// SSE con fetch + ReadableStream en lugar de EventSource (ADR 0004): así se manda
// `Last-Event-ID` al reconectar a mano y se controla la espera entre reintentos.
import { API_BASE, errorDesde } from "./client";
import type { RunEvent } from "./types";

export interface MensajeSSE {
  id: string | null;
  event: string | null;
  data: string;
}

/**
 * Parser incremental de text/event-stream. Recibe trozos de texto como lleguen de la red
 * (un evento puede venir partido en dos trozos) y devuelve los mensajes completos.
 * Los comentarios (`: heartbeat`) se ignoran.
 */
export class ParserSSE {
  private buffer = "";
  private crPendiente = false; // un "\r" al final del trozo puede ser la mitad de un "\r\n"

  push(trozo: string): MensajeSSE[] {
    let texto = (this.crPendiente ? "\r" : "") + trozo;
    this.crPendiente = texto.endsWith("\r");
    if (this.crPendiente) texto = texto.slice(0, -1);
    this.buffer += texto.replace(/\r\n?/g, "\n");
    const mensajes: MensajeSSE[] = [];
    let fin: number;
    while ((fin = this.buffer.indexOf("\n\n")) !== -1) {
      const bloque = this.buffer.slice(0, fin);
      this.buffer = this.buffer.slice(fin + 2);
      let id: string | null = null;
      let event: string | null = null;
      const datos: string[] = [];
      for (const linea of bloque.split("\n")) {
        if (!linea || linea.startsWith(":")) continue;
        const i = linea.indexOf(":");
        const campo = i === -1 ? linea : linea.slice(0, i);
        const valor = i === -1 ? "" : linea.slice(i + 1).replace(/^ /, "");
        if (campo === "data") datos.push(valor);
        else if (campo === "id") id = valor;
        else if (campo === "event") event = valor;
      }
      if (datos.length) mensajes.push({ id, event, data: datos.join("\n") });
    }
    return mensajes;
  }
}

export type EstadoConexion = "conectando" | "abierta" | "reconectando" | "cerrada";

export interface OpcionesStream {
  onEvent: (evento: RunEvent) => void;
  onConexion?: (estado: EstadoConexion, intento: number) => void;
  onError?: (error: Error) => void;
  signal: AbortSignal;
  /** Para tests: la espera entre reintentos. */
  esperaMs?: (intento: number) => number;
}

const esperaPorDefecto = (intento: number) => Math.min(1000 * 2 ** intento, 15_000);
const FINALES = new Set(["run.completed", "run.failed"]);

function dormir(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve) => {
    const t = setTimeout(resolve, ms);
    signal.addEventListener("abort", () => (clearTimeout(t), resolve()), { once: true });
  });
}

/**
 * Sigue los eventos de un run hasta `run.completed` / `run.failed` (o hasta que se aborte).
 * Si la conexión se corta, reintenta con espera exponencial y `Last-Event-ID`: la API
 * retoma DESPUÉS de ese evento, así que no se pierde ni se repite nada.
 */
export async function seguirRun(runId: string, opciones: OpcionesStream): Promise<void> {
  const { onEvent, onConexion, onError, signal } = opciones;
  const espera = opciones.esperaMs ?? esperaPorDefecto;
  let ultimoId: string | null = null;
  let intento = 0;

  while (!signal.aborted) {
    onConexion?.(intento === 0 ? "conectando" : "reconectando", intento);
    try {
      const r = await fetch(`${API_BASE}/runs/${runId}/stream`, {
        headers: { Accept: "text/event-stream", ...(ultimoId ? { "Last-Event-ID": ultimoId } : {}) },
        signal,
      });
      // 4xx: el run no existe o el id es inválido; reintentar no lo arregla.
      if (r.status >= 400 && r.status < 500) throw Object.assign(await errorDesde(r), { definitivo: true });
      if (!r.ok || !r.body) throw await errorDesde(r);
      onConexion?.("abierta", intento);
      intento = 0;
      const parser = new ParserSSE();
      const lector = r.body.pipeThrough(new TextDecoderStream()).getReader();
      for (;;) {
        const { value, done } = await lector.read();
        if (done) break;
        for (const m of parser.push(value)) {
          if (m.id) ultimoId = m.id;
          let evento: RunEvent;
          try {
            evento = JSON.parse(m.data) as RunEvent;
          } catch {
            continue;
          }
          onEvent(evento);
          if (FINALES.has(evento.type)) {
            onConexion?.("cerrada", 0);
            await lector.cancel().catch(() => undefined);
            return;
          }
        }
      }
      // El servidor cerró sin evento final (reinicio, proxy): se reconecta desde el último id.
    } catch (e) {
      if (signal.aborted) break;
      if ((e as { definitivo?: boolean }).definitivo) {
        onError?.(e as Error);
        onConexion?.("cerrada", 0);
        return;
      }
      onError?.(e as Error);
    }
    intento += 1;
    await dormir(espera(intento), signal);
  }
  onConexion?.("cerrada", 0);
}
