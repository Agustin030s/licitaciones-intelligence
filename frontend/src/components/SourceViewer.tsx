// Visor de fuentes: pestañas con las citas de la respuesta elegida y la página como una HOJA (clara
// también en modo oscuro: es papel) con el fragmento citado resaltado.
import { Fragment, useEffect, useState } from "react";
import { api } from "../api/client";
import type { DocumentOut, PageOut, RunOut } from "../api/types";
import { citasDelRun, datosPortal, fragmentosCitados, motivoCita, ROTULO_PORTAL, type CitaRef } from "../lib/citas";
import { etiquetaCita, nombreDocumento } from "../lib/presentacion";
import { parrafos, ubicarCita, type Rango } from "../lib/resaltado";
import { useApp } from "./contexto";
import { cx, enlace } from "./ui";

export function SourceViewer({ onCerrar }: { onCerrar?: () => void }) {
  const { citaAbierta, abrirCita, docs } = useApp();
  if (!citaAbierta) {
    return (
      <div className="flex h-full flex-col items-center justify-center gap-2 bg-desk px-10 text-center">
        <div aria-hidden="true" className="mb-2 h-24 w-20 rounded-sm border border-rule bg-sheet" />
        <p className="text-sm font-semibold">Visor de fuentes</p>
        <p className="max-w-xs text-[13px] text-muted">Hacé clic en una cita de la respuesta para ver la página del documento, con el fragmento citado resaltado.</p>
      </div>
    );
  }
  const { run, clave } = citaAbierta;
  const citas = citasDelRun(run.final_answer, run.result);
  const actual = citas.find((c) => c.clave === clave) ?? citas[0];
  return (
    <div className="flex h-full min-h-0 flex-col bg-desk">
      <Encabezado cita={actual} docs={docs} onCerrar={onCerrar}>
        <div role="tablist" aria-label="Citas de la respuesta" className="mt-2.5 flex flex-wrap gap-1.5">
          {citas.map((c) => (
            <button
              key={c.clave}
              role="tab"
              type="button"
              aria-selected={c.clave === actual?.clave}
              onClick={() => abrirCita(run, c.clave)}
              className={cx(
                "rounded-full border px-[9px] py-[3px] text-xs font-semibold",
                c.clave === actual?.clave ? "border-accent bg-accent-soft text-accent" : "border-rule bg-surface text-muted hover:text-ink",
              )}
            >
              {c.tipo === "cita" ? etiquetaCita(c.docId, c.page, docs) : `COMPR.AR ${c.proceso}`}
            </button>
          ))}
        </div>
      </Encabezado>
      {actual?.tipo === "portal" ? (
        <Portal run={run} proceso={actual.proceso} />
      ) : actual ? (
        <Hoja key={actual.clave} run={run} docId={actual.docId} pagina={actual.page} doc={docs.get(actual.docId)} />
      ) : null}
    </div>
  );
}

function Encabezado({ cita, docs, onCerrar, children }: { cita: CitaRef | undefined; docs: Map<string, DocumentOut>; onCerrar?: () => void; children: React.ReactNode }) {
  let titulo = "Datos del portal COMPR.AR";
  let meta = "metadata.csv, campo «Fecha y hora acto de apertura» y montos";
  if (cita?.tipo === "cita") {
    const doc = docs.get(cita.docId);
    const pliego = doc?.doc_type === "pliego" || cita.docId.startsWith("pliego-");
    titulo = pliego ? "Pliego de bases y condiciones particulares" : nombreDocumento(doc, cita.docId);
    const organismo = doc?.organismo?.replace(/\s*\([^)]*\)\s*$/, "");
    meta = [pliego ? [organismo, doc?.numero_proceso].filter(Boolean).join(", ") : "Normativa", `Página ${cita.page}${doc ? ` de ${doc.pages}` : ""}`]
      .filter(Boolean)
      .join(". ");
  }
  return (
    <div className="border-b border-rule bg-surface px-[18px] py-3">
      <div className="flex items-start gap-2">
        <div className="min-w-0 flex-1">
          <h2 className="text-sm font-bold">{titulo}</h2>
          <p className="mt-0.5 text-[12.5px] text-muted">{meta}</p>
        </div>
        {onCerrar && (
          <button type="button" onClick={onCerrar} className="rounded-md px-2 py-0.5 text-muted hover:text-ink" aria-label="Cerrar el visor">
            ✕
          </button>
        )}
      </div>
      {children}
    </div>
  );
}

function Portal({ run, proceso }: { run: RunOut; proceso: string }) {
  const filas = datosPortal(run.result, proceso);
  return (
    <div className="relative min-h-0 flex-1 overflow-y-auto px-[26px] py-[22px]">
      <div className="bg-sheet px-10 py-8 text-[13.5px] text-sheet-ink shadow-[0_1px_2px_rgba(22,33,43,.08),0_8px_24px_rgba(22,33,43,.06)]">
        <div className="mb-4 flex justify-between border-b border-sheet-rule pb-2 text-[10.5px] text-[#8A98A3]">
          <span>COMPR.AR {proceso}</span>
          <span>metadata.csv</span>
        </div>
        {filas.length ? (
          <dl className="space-y-3 font-serif">
            {filas.map((d) => (
              <div key={d.campo}>
                <dt className="font-sans text-xs text-[#5B6B78]">{ROTULO_PORTAL[d.campo] ?? d.campo}</dt>
                <dd className="text-[15px]">{d.valor}</dd>
              </div>
            ))}
          </dl>
        ) : (
          <p>Este análisis no guardó datos del portal para ese proceso.</p>
        )}
        <p className="mt-6 font-sans text-xs text-[#5B6B78]">
          Precedencia: texto del pliego, después datos del portal, después redacción del modelo. El monto adjudicado es una referencia histórica, nunca el monto estimado.
        </p>
      </div>
    </div>
  );
}

function Hoja({ run, docId, pagina: inicial, doc }: { run: RunOut; docId: string; pagina: number; doc: DocumentOut | undefined }) {
  const [pagina, setPagina] = useState(inicial);
  const [datos, setDatos] = useState<PageOut | null>(null);
  const [error, setError] = useState<string | null>(null);
  const fragmentos = fragmentosCitados(run.result, docId, pagina);

  useEffect(() => {
    let vigente = true;
    setDatos(null);
    setError(null);
    api
      .pagina(docId, pagina, fragmentosCitados(run.result, docId, pagina)[0])
      .then((p) => vigente && setDatos(p))
      .catch((e: Error) => vigente && setError(e.message));
    return () => {
      vigente = false;
    };
  }, [docId, pagina, run.result]);

  const total = datos?.total_pages ?? doc?.pages ?? null;
  const citada = pagina === inicial;
  const ubicacion = datos && citada ? ubicarCita(datos.text, datos.highlight ? [datos.highlight, ...fragmentos] : fragmentos) : null;
  const leyenda = !citada
    ? "Página vecina a la citada"
    : ubicacion?.exacta === false
      ? `${motivoCita(run.result, docId, pagina)}. No se encontró el texto exacto: se marcó el párrafo más parecido.`
      : !fragmentos.length && !datos?.highlight
        ? `${motivoCita(run.result, docId, pagina)}. La respuesta no guardó el texto exacto, así que no hay resaltado.`
        : motivoCita(run.result, docId, pagina);

  return (
    <>
      <div className="relative min-h-0 flex-1 overflow-y-auto px-[26px] py-[22px] max-sm:px-3">
        <p className="mb-3 flex items-center gap-2 text-[12.5px] text-muted">
          {citada && ubicacion && <i aria-hidden="true" className="h-3 w-[22px] flex-none rounded-sm bg-marker" />}
          {leyenda}
        </p>
        <div className="bg-sheet px-10 pb-[30px] pt-[34px] font-serif text-[13.5px] leading-[1.62] text-sheet-ink shadow-[0_1px_2px_rgba(22,33,43,.08),0_8px_24px_rgba(22,33,43,.06)] max-sm:px-5">
          <div className="mb-4 flex justify-between gap-3 border-b border-sheet-rule pb-2 font-sans text-[10.5px] text-[#8A98A3]">
            <span className="truncate">{datos?.documento_gde ?? nombreDocumento(doc, docId)}</span>
            <span className="whitespace-nowrap">
              Página {pagina}
              {total ? ` de ${total}` : ""}
            </span>
          </div>
          {error && <p className="font-sans text-[13px] text-[#B4432F]">No se pudo abrir la página: {error}</p>}
          {!datos && !error && (
            <div className="space-y-2.5" aria-label="Cargando la página">
              {[11, 12, 10, 12, 8, 12, 11, 6].map((w, i) => (
                <span key={i} className="block h-3 rounded bg-[#E7ECEF] motion-safe:animate-pulse" style={{ width: `${w * 8}%` }} />
              ))}
            </div>
          )}
          {datos && <TextoHoja texto={datos.text} marcas={ubicacion?.rangos ?? []} />}
        </div>
      </div>
      <nav aria-label="Páginas" className="flex flex-wrap items-center justify-center gap-3 border-t border-rule bg-surface p-2.5 text-[12.5px] text-muted">
        <button type="button" className="hover:text-ink disabled:opacity-40" disabled={pagina <= 1} onClick={() => setPagina(pagina - 1)}>
          ‹ Anterior
        </button>
        <span>Página {pagina}</span>
        <button type="button" className="hover:text-ink disabled:opacity-40" disabled={!!total && pagina >= total} onClick={() => setPagina(pagina + 1)}>
          Siguiente ›
        </button>
        {datos?.pdf_url && (
          <a href={datos.pdf_url} target="_blank" rel="noreferrer" className={enlace}>
            Abrir PDF original
          </a>
        )}
      </nav>
    </>
  );
}

/** Une las líneas cortadas del PDF dentro de cada párrafo (y los guiones de corte) para justificar. */
const unirLineas = (t: string) => t.replace(/-\n[ \t]*/g, "").replace(/\s*\n\s*/g, " ");

/** Algunos PDF dejan una línea en blanco a mitad de oración: si el bloque anterior no cierra con
 *  puntuación y el siguiente empieza en minúscula, son el mismo párrafo. */
function unirCortes(texto: string, bloques: Rango[]): Rango[] {
  const salida: Rango[] = [];
  for (const b of bloques) {
    const previo = salida.at(-1);
    const sigue = /^[a-záéíóúñü(]/.test(texto.slice(b.inicio, b.fin).trimStart());
    if (previo && sigue && !/[.:;!?]\s*$/.test(texto.slice(previo.inicio, previo.fin))) previo.fin = b.fin;
    else salida.push({ ...b });
  }
  return salida;
}

function TextoHoja({ texto, marcas }: { texto: string; marcas: Rango[] }) {
  return (
    <>
      {unirCortes(texto, parrafos(texto)).map((p, i) => {
        const partes: { t: string; m: boolean }[] = [];
        let desde = p.inicio;
        for (const r of marcas) {
          const a = Math.max(r.inicio, p.inicio);
          const b = Math.min(r.fin, p.fin);
          if (a >= b) continue;
          if (a > desde) partes.push({ t: texto.slice(desde, a), m: false });
          partes.push({ t: texto.slice(a, b), m: true });
          desde = b;
        }
        if (desde < p.fin) partes.push({ t: texto.slice(desde, p.fin), m: false });
        const plano = texto.slice(p.inicio, p.fin).trim();
        // Una línea corta que termina sin punto suele ser un título ("Artículo 7. ...").
        const esTitulo = !plano.includes("\n") && plano.length < 90 && !/[.;,]$/.test(plano) && /^[A-ZÁÉÍÓÚÑ0-9]/.test(plano);
        const Etiqueta = esTitulo ? "h3" : "p";
        return (
          <Etiqueta
            key={i}
            className={esTitulo ? "mb-1.5 mt-3.5 text-sm font-semibold" : "mb-[9px] text-justify hyphens-auto"}
            lang="es"
          >
            {partes.map((x, j) =>
              x.m ? (
                <mark key={j} className="resaltador">
                  {unirLineas(x.t)}
                </mark>
              ) : (
                <Fragment key={j}>{unirLineas(x.t)}</Fragment>
              ),
            )}
          </Etiqueta>
        );
      })}
    </>
  );
}
