// Panel central: encabezado del caso, los turnos de la conversación y el compositor. Un run activo
// por thread (la API responde 409 si no): mientras hay uno, el envío queda deshabilitado.
import { useCallback, useEffect, useRef, useState } from "react";
import { api, claveIdempotencia } from "../api/client";
import { TERMINALES, type DocumentOut, type RunOut, type ThreadOut } from "../api/types";
import { CaseHeader } from "./CaseHeader";
import { Composer, type Pregunta } from "./Composer";
import { AvisoError, Placeholder } from "./ui";
import { VistaRun } from "./VistaRun";

export function Conversacion({
  thread,
  pliegos,
  onThreadCreado,
  onCambio,
}: {
  thread: ThreadOut | null;
  pliegos: DocumentOut[];
  onThreadCreado: (t: ThreadOut) => void;
  onCambio: () => void;
}) {
  const [runs, setRuns] = useState<RunOut[] | null>(thread ? null : []);
  const [error, setError] = useState<unknown>(null);
  const fin = useRef<HTMLDivElement>(null);
  const threadId = thread?.thread_id ?? null;

  useEffect(() => {
    if (!threadId) return;
    let vigente = true;
    api
      .runsDe(threadId)
      .then((rs) => vigente && setRuns([...rs].sort((a, b) => a.created_at.localeCompare(b.created_at))))
      .catch((e) => vigente && setError(e));
    return () => {
      vigente = false;
    };
  }, [threadId]);

  useEffect(() => {
    fin.current?.scrollIntoView({ block: "end", behavior: "smooth" });
  }, [runs?.length]);

  const cambio = useCallback(
    (r: RunOut) => {
      setRuns((rs) => rs?.map((x) => (x.run_id === r.run_id ? r : x)) ?? rs);
      if (TERMINALES.has(r.status) || r.status === "AWAITING_APPROVAL") onCambio();
    },
    [onCambio],
  );

  const enCurso = runs?.some((r) => !TERMINALES.has(r.status)) ?? false;
  const ultimo = runs?.at(-1);

  async function enviar(p: Pregunta, clave: string): Promise<boolean> {
    setError(null);
    try {
      if (!threadId) {
        // Thread nuevo: se crea y se encola el run. Al cambiar el thread seleccionado, este panel
        // se vuelve a montar y carga los runs desde la API.
        const nuevo = await api.crearThread(p.message.slice(0, 80));
        await api.crearRun(nuevo.thread_id, p, clave);
        onThreadCreado(nuevo);
        return true;
      }
      const aceptado = await api.crearRun(threadId, p, clave);
      const run = await api.run(aceptado.run_id);
      setRuns((rs) => (rs?.some((r) => r.run_id === run.run_id) ? rs : [...(rs ?? []), run]));
      onCambio();
      return true;
    } catch (e) {
      setError(e);
      return false;
    }
  }

  const reintentar = (r: RunOut) =>
    void enviar(
      { message: r.message, licitacion_id: r.licitacion_id ?? undefined, as_of_date: r.as_of_date ?? undefined },
      claveIdempotencia(),
    );

  return (
    <div className="flex h-full min-h-0 flex-col">
      {/* `relative`: los textos sr-only (position: absolute) se ubican respecto de este contenedor.
          Sin él quedan anclados al documento, lo estiran más allá de la ventana y aparece un
          scroll de página que deja una franja vacía debajo del chat. */}
      <div className="relative min-h-0 flex-1 overflow-y-auto px-8 pb-4 pt-5 max-md:px-4">
        <CaseHeader thread={thread} runs={runs} />

        {runs === null && !error && (
          <div aria-label="Cargando la conversación" className="space-y-4">
            <div className="flex justify-end">
              <Placeholder className="h-11 w-2/3 rounded-xl" />
            </div>
            <Placeholder className="h-[92px] w-full rounded-t-[10px]" />
            <Placeholder className="h-56 w-full rounded-b-[10px]" />
          </div>
        )}

        {runs?.length === 0 && (
          <div className="rounded-[10px] border border-dashed border-rule px-5 py-6 text-[13.5px] text-muted">
            <p className="font-semibold text-ink">Cómo empezar</p>
            <ul className="mt-1.5 list-disc space-y-1 pl-5">
              <li>“¿Nos conviene presentarnos? Resumime los requisitos que no cumplimos.” con una licitación elegida.</li>
              <li>“¿Qué plazo de mantenimiento de oferta fija el Decreto 1030/2016?” sin licitación.</li>
              <li>“Compará las garantías de ANSES y Prefectura.”</li>
            </ul>
            <p className="mt-2">Cada dato de la respuesta cita la página del documento de donde sale.</p>
          </div>
        )}

        {runs?.map((r) => (
          <VistaRun key={r.run_id} inicial={r} onCambio={cambio} onReintentar={reintentar} />
        ))}
        <div ref={fin} />
      </div>

      <div className="mx-8 mb-5 mt-2 max-md:mx-4 max-md:mb-3">
        {error != null && (
          <div className="mb-2">
            <AvisoError error={error} titulo="No se pudo enviar la pregunta" />
          </div>
        )}
        <Composer
          key={`${threadId ?? "nueva"}-${runs === null ? "cargando" : "lista"}`}
          pliegos={pliegos}
          inicial={{ licitacion_id: ultimo?.licitacion_id ?? (thread?.licitacion_ids.length === 1 ? thread.licitacion_ids[0] : null), as_of_date: ultimo?.as_of_date }}
          bloqueado={enCurso ? "Hay un análisis en curso en esta conversación: esperá a que termine, respondé la aprobación o cancelalo." : null}
          onEnviar={enviar}
        />
      </div>
    </div>
  );
}
