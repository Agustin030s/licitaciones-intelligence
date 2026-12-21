// Caja de la pregunta: texto, chip de licitación, chip de fecha de referencia y Enviar (Ctrl+Enter).
import { useId, useRef, useState, type FormEvent, type KeyboardEvent } from "react";
import { claveIdempotencia } from "../api/client";
import type { DocumentOut } from "../api/types";
import { fechaCorta } from "../lib/presentacion";
import { boton, cx } from "./ui";

export interface Pregunta {
  message: string;
  licitacion_id?: string;
  as_of_date?: string;
}

const chip = "inline-flex h-[30px] items-center gap-1.5 rounded-md border border-rule bg-paper px-2.5 text-[12.5px] text-ink";

export function Composer({
  pliegos,
  bloqueado,
  inicial,
  onEnviar,
}: {
  pliegos: DocumentOut[];
  bloqueado: string | null;
  inicial?: { licitacion_id?: string | null; as_of_date?: string | null };
  onEnviar: (p: Pregunta, idempotencyKey: string) => Promise<boolean>;
}) {
  const [mensaje, setMensaje] = useState("");
  const [licitacion, setLicitacion] = useState(inicial?.licitacion_id ?? "");
  const [fecha, setFecha] = useState(inicial?.as_of_date ?? "");
  const [enviando, setEnviando] = useState(false);
  // Una clave por pregunta: si el envío falla por la red y se reintenta, la API no duplica el run.
  const clave = useRef(claveIdempotencia());
  const id = useId();
  const valido = mensaje.trim().length >= 3 && !bloqueado && !enviando;

  async function enviar(e?: FormEvent) {
    e?.preventDefault();
    if (!valido) return;
    setEnviando(true);
    const ok = await onEnviar(
      { message: mensaje.trim(), licitacion_id: licitacion || undefined, as_of_date: fecha || undefined },
      clave.current,
    );
    setEnviando(false);
    if (ok) {
      setMensaje("");
      clave.current = claveIdempotencia();
    }
  }

  function atajo(e: KeyboardEvent<HTMLTextAreaElement>) {
    if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) void enviar();
  }

  return (
    <form onSubmit={enviar} aria-label="Nueva pregunta" className="rounded-xl border border-rule bg-surface px-3.5 py-3">
      <label htmlFor={`${id}-m`} className="sr-only">
        Pregunta
      </label>
      <textarea
        id={`${id}-m`}
        rows={2}
        maxLength={4000}
        value={mensaje}
        onChange={(e) => setMensaje(e.target.value)}
        onKeyDown={atajo}
        placeholder="Preguntá sobre esta licitación, la normativa o comparala con otra…"
        aria-describedby={`${id}-ayuda`}
        className="min-h-11 w-full resize-none bg-transparent text-[14.5px] text-ink outline-none focus-visible:outline-none"
      />
      <div className="flex flex-wrap items-center gap-2">
        <label className={chip}>
          <small className="text-[11.5px] text-muted">Licitación</small>
          <select
            aria-label="Licitación"
            value={licitacion}
            onChange={(e) => setLicitacion(e.target.value)}
            className="bg-transparent text-[13px] tabular-nums text-ink"
          >
            <option value="">Ninguna</option>
            {pliegos.map((d) => (
              <option key={d.doc_id} value={d.doc_id} title={d.titulo_corto ?? undefined}>
                {d.numero_proceso ?? d.doc_id}
              </option>
            ))}
          </select>
        </label>
        {/* El input de fecha nativo muestra el formato del sistema (mm/dd en un Windows en inglés):
            se superpone transparente y el chip muestra la fecha en dd/mm/aaaa. */}
        <label className={cx(chip, "relative focus-within:outline-2 focus-within:outline-accent")}>
          <small className="text-[11.5px] text-muted">Analizar al</small>
          <span className="text-[13px] tabular-nums">{fecha ? fechaCorta(fecha) : "hoy"}</span>
          <input
            type="date"
            value={fecha}
            onChange={(e) => setFecha(e.target.value)}
            onClick={(e) => e.currentTarget.showPicker?.()}
            aria-label="Fecha de referencia del análisis"
            className="absolute inset-0 cursor-pointer opacity-0"
          />
        </label>
        {fecha && (
          <button type="button" className="text-xs text-muted hover:text-ink" onClick={() => setFecha("")}>
            Usar hoy
          </button>
        )}
        <button type="submit" className={cx(boton.base, boton.primario, "ml-auto")} disabled={!valido}>
          {enviando ? "Enviando…" : "Enviar"}
        </button>
      </div>
      {/* Como en el diseño, sin texto de ayuda visible salvo cuando el envío está bloqueado. */}
      <p id={`${id}-ayuda`} className={bloqueado ? "mt-1.5 text-xs text-unk" : "sr-only"}>
        {bloqueado ??
          "Ctrl+Enter envía. Sin fecha se analiza al día de hoy; con una fecha anterior a la apertura se ve el análisis completo de un proceso ya cerrado."}
      </p>
    </form>
  );
}
