// @vitest-environment node
// En node: ReadableStream y TextDecoderStream son los nativos (jsdom no los expone todos).
import { afterEach, describe, expect, it, vi } from "vitest";
import { ParserSSE, seguirRun } from "../api/sse";
import type { RunEvent } from "../api/types";

describe("ParserSSE", () => {
  it("arma eventos aunque lleguen partidos e ignora los heartbeats", () => {
    const p = new ParserSSE();
    expect(p.push('id: 1-0\nevent: token\ndata: {"type":"tok')).toEqual([]);
    expect(p.push('en","text":"Ho"}\n\n: heartbeat\n\nid: 2-0\r\ndata: {"a":1}\r\n\r\n')).toEqual([
      { id: "1-0", event: "token", data: '{"type":"token","text":"Ho"}' },
      { id: "2-0", event: null, data: '{"a":1}' },
    ]);
  });

  it("no parte un \\r\\n que llega en dos trozos", () => {
    const p = new ParserSSE();
    expect(p.push("data: x\r")).toEqual([]);
    expect(p.push("\n\r\n")).toEqual([{ id: null, event: null, data: "x" }]);
  });

  it("une varias líneas data", () => {
    expect(new ParserSSE().push("data: a\ndata: b\n\n")).toEqual([{ id: null, event: null, data: "a\nb" }]);
  });
});

const sse = (id: string, e: Partial<RunEvent> & { type: string }) =>
  `id: ${id}\nevent: ${e.type}\ndata: ${JSON.stringify({ run_id: "r1", ts: "2026-12-20T00:00:00Z", ...e })}\n\n`;

function respuesta(trozos: string[], status = 200): Response {
  const cuerpo = new ReadableStream<Uint8Array>({
    start(c) {
      for (const t of trozos) c.enqueue(new TextEncoder().encode(t));
      c.close();
    },
  });
  return new Response(cuerpo, { status, headers: { "Content-Type": "text/event-stream" } });
}

afterEach(() => vi.unstubAllGlobals());

describe("seguirRun", () => {
  it("reconecta con Last-Event-ID y termina en run.completed", async () => {
    const pedidos: (string | null)[] = [];
    const fetchFalso = vi.fn(async (_url: string, init: RequestInit) => {
      pedidos.push((init.headers as Record<string, string>)["Last-Event-ID"] ?? null);
      return pedidos.length === 1
        ? respuesta([sse("1-0", { type: "agent.started", agent: "supervisor" })]) // se corta sin cierre
        : respuesta([sse("2-0", { type: "run.completed", status: "DONE", final_answer: "ok", usage: {} as never })]);
    });
    vi.stubGlobal("fetch", fetchFalso);
    const tipos: string[] = [];
    const estados: string[] = [];
    await seguirRun("r1", {
      signal: new AbortController().signal,
      onEvent: (e) => tipos.push(e.type),
      onConexion: (s) => estados.push(s),
      esperaMs: () => 0,
    });
    expect(pedidos).toEqual([null, "1-0"]);
    expect(tipos).toEqual(["agent.started", "run.completed"]);
    expect(estados).toContain("reconectando");
    expect(estados.at(-1)).toBe("cerrada");
  });

  it("no reintenta un 404", async () => {
    const problema = { title: "No encontrado", status: 404, code: "not_found", detail: "No existe el run r1." };
    const fetchFalso = vi.fn(async () => new Response(JSON.stringify(problema), { status: 404 }));
    vi.stubGlobal("fetch", fetchFalso);
    const errores: string[] = [];
    await seguirRun("r1", {
      signal: new AbortController().signal,
      onEvent: () => undefined,
      onError: (e) => errores.push(e.message),
      esperaMs: () => 0,
    });
    expect(fetchFalso).toHaveBeenCalledTimes(1);
    expect(errores).toEqual(["No existe el run r1."]);
  });
});
