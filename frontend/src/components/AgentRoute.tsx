// "Recorrido de los agentes": un paso por agente, en una línea, con su estado, su duración y un
// resumen de herramientas. Se arma en vivo con agent.started / agent.finished / tool.called.
import { useId, useState } from "react";
import { NOMBRE_AGENTE, resumenHerramientas, segundos } from "../lib/presentacion";
import type { PasoRuta } from "../lib/timeline";
import { cx } from "./ui";

const ESTADO_PASO: Record<PasoRuta["estado"], string> = {
  pendiente: "pendiente",
  en_curso: "en curso",
  hecho: "hecho",
  fallo: "falló",
};

function detalle(p: PasoRuta, validacion: boolean | null): string {
  if (p.estado === "pendiente") return "Pendiente";
  if (p.estado === "fallo") return "Falló";
  if (p.agent === "validation" && p.estado === "hecho" && validacion !== null) return validacion ? "Aprobada" : "Con observaciones";
  const partes = [p.estado === "en_curso" && p.durationMs === 0 ? "En curso…" : segundos(p.durationMs)];
  const tools = resumenHerramientas(p.tools);
  if (tools) partes.push(tools);
  return partes.join(", ");
}

export function AgentRoute({ pasos, validacion, cargando }: { pasos: PasoRuta[]; validacion: boolean | null; cargando: boolean }) {
  const [abierto, setAbierto] = useState(false);
  const idDetalle = useId();
  const total = pasos.reduce((t, p) => t + p.durationMs, 0);

  return (
    <section aria-label="Recorrido de los agentes" className="rounded-t-[10px] border border-b-0 border-rule bg-surface px-4 pb-3 pt-3">
      <div className="mb-2.5 flex justify-between gap-4 text-[12.5px] text-muted">
        <span>
          <b className="font-semibold text-ink">Recorrido de los agentes</b>
          {total > 0 && <> en {segundos(total)}</>}
        </span>
        {pasos.some((p) => p.tools.length) && (
          <button type="button" className="hover:text-ink" aria-expanded={abierto} aria-controls={idDetalle} onClick={() => setAbierto(!abierto)}>
            {abierto ? "Ocultar herramientas" : "Ver herramientas usadas"}
          </button>
        )}
      </div>

      {cargando && !pasos.length ? (
        <div className="grid grid-cols-6 gap-3" aria-hidden="true">
          {Array.from({ length: 6 }, (_, i) => (
            <div key={i} className="space-y-1.5 pt-1">
              <span className="block size-3.5 rounded-full bg-track" />
              <span className="block h-3 w-16 rounded bg-track" />
              <span className="block h-3 w-10 rounded bg-track" />
            </div>
          ))}
        </div>
      ) : (
        <ol className="grid gap-y-3 [grid-template-columns:repeat(auto-fit,minmax(110px,1fr))] md:[grid-template-columns:repeat(var(--n),minmax(0,1fr))]" style={{ ["--n" as string]: Math.max(pasos.length, 1) }}>
          {pasos.map((p, i) => (
            <li key={p.agent} className="relative pr-2 pt-[18px]">
              {/* tramo de la línea hasta el paso siguiente */}
              <span
                aria-hidden="true"
                className={cx(
                  "absolute top-1.5 h-0.5",
                  i === 0 ? "left-[7px]" : "left-0",
                  i === pasos.length - 1 ? "w-2" : "right-0",
                  p.estado === "pendiente" ? "bg-rule" : "bg-accent",
                )}
              />
              <i
                aria-hidden="true"
                className={cx(
                  "absolute left-0 top-0 size-3.5 rounded-full border-2",
                  p.estado === "hecho" && p.agent === "validation" && validacion !== false
                    ? "border-ok bg-ok"
                    : p.estado === "hecho"
                      ? "border-accent bg-accent"
                      : p.estado === "en_curso"
                        ? "border-accent bg-surface motion-safe:animate-pulse"
                        : p.estado === "fallo"
                          ? "border-bad bg-bad"
                          : "border-rule bg-surface",
                )}
              />
              <b className={cx("block text-[12.5px] font-semibold", p.estado === "pendiente" && "text-muted")}>
                {NOMBRE_AGENTE[p.agent] ?? p.agent}
                <span className="sr-only">: {ESTADO_PASO[p.estado]}</span>
              </b>
              <span className="block text-xs text-muted">{detalle(p, validacion)}</span>
            </li>
          ))}
        </ol>
      )}

      {abierto && (
        <ul id={idDetalle} className="mt-3 space-y-2 border-t border-rule-soft pt-3 text-[12.5px]">
          {pasos
            .filter((p) => p.tools.length)
            .map((p) => (
              <li key={p.agent}>
                <b className="font-semibold">{NOMBRE_AGENTE[p.agent] ?? p.agent}</b>
                <ul className="mt-0.5 space-y-0.5 text-muted">
                  {p.detalles.flatMap((d) => d.tools).map((t, i) => (
                    <li key={i}>
                      <span className={t.ok === false ? "text-bad" : t.ok ? "text-ok" : ""}>{t.ok === null ? "…" : t.ok ? "✓" : "✗"}</span>{" "}
                      <code className="text-ink">{t.tool}</code>
                      {Object.keys(t.args).length > 0 && <span> ({argumentos(t.args)})</span>}
                      {t.summary && <span>: {t.summary}</span>}
                      {t.durationMs !== null && <span>, {segundos(t.durationMs)}</span>}
                    </li>
                  ))}
                </ul>
              </li>
            ))}
        </ul>
      )}
    </section>
  );
}

function argumentos(args: Record<string, unknown>): string {
  const texto = Object.entries(args)
    .map(([k, v]) => `${k}: ${typeof v === "string" ? v : JSON.stringify(v)}`)
    .join(", ");
  return texto.length > 110 ? `${texto.slice(0, 110)}…` : texto;
}
