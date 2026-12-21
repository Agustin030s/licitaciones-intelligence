// Barra lateral: "Nueva consulta" y las conversaciones agrupadas por fecha. El título sale de la
// licitación (objeto abreviado + organismo) o de la primera pregunta, nunca del id técnico.
import type { ThreadOut } from "../api/types";
import { agruparPorFecha, ESTADO_RUN, subtituloConversacion, tituloConversacion } from "../lib/presentacion";
import { useApp } from "./contexto";
import { AvisoError, boton, cx, Pill, Placeholder } from "./ui";

export function Sidebar({
  threads,
  error,
  seleccionado,
  onSeleccionar,
  onNueva,
}: {
  threads: ThreadOut[] | null;
  error: unknown;
  seleccionado: string | null;
  onSeleccionar: (t: ThreadOut) => void;
  onNueva: () => void;
}) {
  const { docs } = useApp();
  return (
    <nav aria-label="Conversaciones" className="flex h-full min-h-0 flex-col border-r border-rule bg-paper">
      <button type="button" onClick={onNueva} className={cx(boton.base, boton.primario, "m-4 h-[38px]")}>
        Nueva consulta
      </button>
      <div className="relative min-h-0 flex-1 overflow-y-auto pb-4">
        {error != null && (
          <div className="px-4">
            <AvisoError error={error} titulo="No se pudieron cargar las conversaciones" />
          </div>
        )}
        {threads === null && !error && (
          <div aria-label="Cargando conversaciones" className="space-y-4 px-5 pt-2">
            {Array.from({ length: 4 }, (_, i) => (
              <div key={i} className="space-y-1.5">
                <Placeholder className="h-3.5 w-48" />
                <Placeholder className="h-3 w-28" />
              </div>
            ))}
          </div>
        )}
        {threads?.length === 0 && <p className="px-5 pt-2 text-[13px] text-muted">Todavía no hay consultas.</p>}
        {threads &&
          agruparPorFecha(threads).map(([grupo, lista]) => (
            <section key={grupo} aria-label={grupo}>
              {/* "Hoy", "Esta semana": muted y no faint, para llegar a contraste AA (12px). */}
              <h2 className="px-5 pb-1.5 pt-2 text-xs font-semibold text-muted">{grupo}</h2>
              <ul>
                {lista.map((t) => {
                  const estado = t.last_status ? ESTADO_RUN[t.last_status] : null;
                  const actual = t.thread_id === seleccionado;
                  return (
                    <li key={t.thread_id}>
                      <button
                        type="button"
                        onClick={() => onSeleccionar(t)}
                        aria-current={actual ? "page" : undefined}
                        className={cx(
                          "block w-full border-l-[3px] px-5 py-2.5 text-left",
                          actual ? "border-accent bg-surface" : "border-transparent hover:bg-surface/60",
                        )}
                      >
                        <span className="line-clamp-2 text-[13.5px] font-semibold leading-[1.35]">{tituloConversacion(t, docs)}</span>
                        <span className="mt-1 flex items-center justify-between gap-2 text-xs text-muted">
                          <span className="truncate">{subtituloConversacion(t, docs)}</span>
                          {estado && <Pill tono={estado.tono}>{estado.texto}</Pill>}
                        </span>
                      </button>
                    </li>
                  );
                })}
              </ul>
            </section>
          ))}
      </div>
    </nav>
  );
}
