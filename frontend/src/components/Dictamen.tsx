// El dictamen: veredicto y puntaje (solo con elegibilidad), el resumen que llega token a token,
// la tabla de requisitos y el pie con validación, llamadas, costo y la traza en Phoenix.
import type { EstadoRequisito, InformeElegibilidad, Recomendacion, RunOut } from "../api/types";
import { claveCita } from "../lib/citas";
import { etiquetaCita, fechaLarga, usd, type TonoEstado } from "../lib/presentacion";
import { useApp } from "./contexto";
import { CitationChip, Respuesta } from "./Respuesta";
import { cx, enlace, PHOENIX_URL, Pill, Placeholder } from "./ui";

const VEREDICTO: Record<Recomendacion, { texto: string; clase: string; barra: string }> = {
  PRESENTARSE: { texto: "Presentarse", clase: "border-ok/40 bg-ok-soft text-ok", barra: "bg-ok" },
  PRESENTARSE_CON_RIESGOS: { texto: "Presentarse con riesgos", clase: "border-unk-edge bg-unk-soft text-unk", barra: "bg-unk" },
  NO_PRESENTARSE: { texto: "No presentarse", clase: "border-bad/40 bg-bad-soft text-bad", barra: "bg-bad" },
};

const ESTADO: Record<EstadoRequisito, { texto: string; tono: TonoEstado }> = {
  cumple: { texto: "Cumple", tono: "ok" },
  no_cumple: { texto: "No cumple", tono: "mal" },
  sin_datos: { texto: "Sin datos", tono: "espera" },
};

export function VerdictBadge({ informe }: { informe: InformeElegibilidad }) {
  const v = VEREDICTO[informe.recomendacion];
  return (
    <div className="flex flex-wrap items-center gap-4 border-b border-rule pb-3.5">
      <div className={cx("rounded-lg border px-3 py-1.5 text-[15px] font-bold", v.clase)}>{v.texto}</div>
      <div className="flex items-center gap-2.5 text-[13px] text-muted">
        <div
          className="h-2 w-[140px] overflow-hidden rounded bg-track"
          role="meter"
          aria-valuemin={0}
          aria-valuemax={100}
          aria-valuenow={informe.puntaje}
          aria-label="Puntaje de elegibilidad"
        >
          <span className={cx("block h-full", v.barra)} style={{ width: `${informe.puntaje}%` }} />
        </div>
        <span>
          <b className="text-[15px] font-semibold text-ink">{informe.puntaje}</b> de 100
        </span>
      </div>
    </div>
  );
}

function TablaRequisitos({ informe, run }: { informe: InformeElegibilidad; run: RunOut }) {
  const { docs } = useApp();
  return (
    <div className="-mx-2 overflow-x-auto">
      <table className="w-full min-w-[34rem] border-collapse text-[13.5px]">
        <caption className="sr-only">Requisitos evaluados</caption>
        <thead>
          <tr>
            <th scope="col" className="border-b border-rule px-2 py-1.5 text-left text-xs font-semibold text-muted">Requisito</th>
            <th scope="col" className="border-b border-rule px-2 py-1.5 text-left text-xs font-semibold text-muted">Estado</th>
            <th scope="col" className="border-b border-rule px-2 py-1.5 text-left text-xs font-semibold text-muted">Evidencia</th>
          </tr>
        </thead>
        <tbody>
          {informe.evaluaciones.map((e, i) => (
            <tr key={i} className="align-top">
              <td className="border-b border-rule-soft px-2 py-[9px]">
                {e.requisito}
                {e.brecha && <span className="mt-0.5 block text-xs text-bad">Brecha: {e.brecha}</span>}
              </td>
              <td className="whitespace-nowrap border-b border-rule-soft px-2 py-[9px]">
                <Pill tono={ESTADO[e.estado].tono}>{ESTADO[e.estado].texto}</Pill>
              </td>
              <td className="border-b border-rule-soft px-2 py-[9px]">
                {e.evidencia}
                {e.cita && (
                  <>
                    {" "}
                    <CitationChip run={run} clave={claveCita(e.cita.doc_id, e.cita.page)}>
                      {etiquetaCita(e.cita.doc_id, e.cita.page, docs, informe.licitacion_id)}
                    </CitationChip>
                  </>
                )}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export function Dictamen({ run, texto, enVivo, activo }: { run: RunOut; texto: string | null; enVivo: boolean; activo: boolean }) {
  const informe = run.result?.eligibility ?? null;
  const validacion = run.result?.validation;

  return (
    <article className="rounded-b-[10px] border border-rule bg-surface px-5 pb-4 pt-[18px]" aria-label="Dictamen">
      {informe && <VerdictBadge informe={informe} />}

      {informe && (informe.proceso_cerrado || informe.avisos.length > 0) && (
        <p className="mt-3 rounded-md bg-unk-soft px-3 py-1.5 text-[13px] text-ink">
          {informe.avisos[0] ?? "Proceso cerrado: análisis retrospectivo"}.{" "}
          {informe.fecha_referencia ? `La apertura ya había pasado al ${fechaLarga(informe.fecha_referencia)}` : "La apertura ya había pasado"}; el plazo no se
          cuenta como incumplimiento de la empresa.
        </p>
      )}

      <div className="max-w-[72ch] pb-2.5 pt-3 text-[14.5px] leading-[1.6]" aria-live="polite" aria-busy={enVivo}>
        {texto ? (
          <>
            <Respuesta texto={texto} run={run} />
            {enVivo && <span aria-hidden="true" className="ml-0.5 inline-block h-4 w-[3px] translate-y-0.5 bg-muted motion-safe:animate-pulse" />}
          </>
        ) : activo ? (
          <div className="space-y-2" aria-label="Preparando la respuesta">
            <Placeholder className="h-3.5 w-11/12" />
            <Placeholder className="h-3.5 w-10/12" />
            <Placeholder className="h-3.5 w-7/12" />
          </div>
        ) : (
          <p className="text-muted">Sin respuesta.</p>
        )}
      </div>

      {informe && <TablaRequisitos informe={informe} run={run} />}

      <footer className="mt-3 flex flex-wrap items-center gap-x-[18px] gap-y-1 text-[12.5px] text-muted">
        {!activo && validacion && (
          <span className={cx("font-semibold", validacion.passed ? "text-ok" : "text-unk")}>
            {validacion.passed ? "Validada por reglas y juez" : "Validación con observaciones"}
          </span>
        )}
        {run.usage.llm_calls > 0 && (
          <span>
            {run.usage.llm_calls} {run.usage.llm_calls === 1 ? "llamada" : "llamadas"} al modelo
          </span>
        )}
        <span>{usd(run.usage.cost_usd)}</span>
        {/* El trace_id está a la vista (y se selecciona con un clic) para cruzar esta respuesta con
            su traza en Phoenix, los logs de la API y el smoke test. Se conoce desde que la ejecución
            arranca: la API lo guarda antes de publicar run.started y la vista recarga el run ahí. */}
        {run.trace_id && (
          <span className="ml-auto inline-flex flex-wrap items-center gap-x-3 gap-y-1">
            <span>
              trace_id{" "}
              <code className="select-all rounded bg-track px-1.5 py-0.5 font-mono text-[11.5px] text-ink">{run.trace_id}</code>
            </span>
            <a className={enlace} href={urlTraza(run.trace_id)} target="_blank" rel="noreferrer">
              Ver traza en Phoenix
              <span className="sr-only"> (se abre en otra pestaña)</span>
            </a>
          </span>
        )}
      </footer>
    </article>
  );
}

export function urlTraza(traceId: string): string {
  return `${PHOENIX_URL}/redirects/traces/${traceId}`;
}
