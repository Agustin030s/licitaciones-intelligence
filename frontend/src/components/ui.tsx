// Piezas visuales compartidas, con los tokens del diseño (index.css). Sin sombras por tarjeta,
// sin gradientes ni mayúsculas decorativas (docs/design/rediseno-interfaz.html).
import type { ReactNode } from "react";
import { ApiError } from "../api/client";
import type { TonoEstado } from "../lib/presentacion";

export function cx(...clases: (string | false | null | undefined)[]): string {
  return clases.filter(Boolean).join(" ");
}

const PILL: Record<TonoEstado, string> = {
  ok: "bg-ok-soft text-ok",
  espera: "bg-unk-soft text-unk",
  mal: "bg-bad-soft text-bad",
  neutro: "bg-neutral-soft text-muted",
};

export function Pill({ tono, children, className }: { tono: TonoEstado; children: ReactNode; className?: string }) {
  return (
    <span className={cx("inline-block whitespace-nowrap rounded-full px-2 py-px text-[11.5px] font-semibold", PILL[tono], className)}>
      {children}
    </span>
  );
}

/** Placeholder con el tamaño final del contenido (en lugar de un spinner a pantalla completa). */
export function Placeholder({ className }: { className?: string }) {
  return <span aria-hidden="true" className={cx("block rounded bg-track motion-safe:animate-pulse", className)} />;
}

export function AvisoError({ error, titulo }: { error: unknown; titulo: string }) {
  const mensaje = error instanceof Error ? error.message : String(error);
  const requestId = error instanceof ApiError ? error.requestId : null;
  return (
    <div role="alert" className="rounded-lg border border-bad bg-bad-soft px-3 py-2 text-[13px] text-ink">
      <p className="font-semibold text-bad">{titulo}</p>
      <p>{mensaje}</p>
      {requestId && <p className="mt-0.5 text-xs text-muted">Código de seguimiento: {requestId}</p>}
    </div>
  );
}

export const boton = {
  base: "inline-flex h-9 items-center justify-center gap-2 rounded-md border px-4 font-semibold disabled:cursor-not-allowed disabled:opacity-50",
  primario: "border-accent bg-accent text-on-accent hover:brightness-110",
  secundario: "border-rule bg-surface text-ink hover:bg-paper",
  chico: "inline-flex h-8 items-center rounded-md border border-rule bg-surface px-2.5 text-[13px] text-muted hover:text-ink",
};

export const enlace = "font-semibold text-accent underline-offset-2 hover:underline";

export const PHOENIX_URL = (import.meta.env.VITE_PHOENIX_URL ?? "http://localhost:6006").replace(/\/$/, "");
