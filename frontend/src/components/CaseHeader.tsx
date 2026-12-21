// Encabezado del caso: título y descripción de la licitación (metadata.csv) y, a la derecha, la
// fecha de referencia del análisis y la apertura ("en N días" o "proceso cerrado").
import type { DocumentOut, RunOut, ThreadOut } from "../api/types";
import { diasEntre, fechaLarga, hoyIso, tituloConversacion, ultimoRunCon } from "../lib/presentacion";
import { useApp } from "./contexto";
import { Placeholder } from "./ui";

function Referencia({ doc, run }: { doc: DocumentOut; run: RunOut | undefined }) {
  const referencia = run?.result?.eligibility?.fecha_referencia ?? run?.as_of_date ?? hoyIso();
  const apertura = doc.fecha_apertura;
  let linea2: string | null = null;
  if (apertura) {
    // Si el backend ya midió el plazo (cálculo dias_hasta_apertura), se usa ese número.
    const calculado = run?.result?.calculations.find((c) => c.nombre === "dias_hasta_apertura")?.valor;
    const dias = calculado ?? diasEntre(referencia, apertura);
    const cerrado = run?.result?.eligibility?.proceso_cerrado ?? dias < 0;
    linea2 = cerrado
      ? `Apertura el ${fechaLarga(apertura)}: proceso cerrado, análisis retrospectivo`
      : `Apertura el ${fechaLarga(apertura, false)}, ${dias === 0 ? "hoy" : `en ${dias} ${dias === 1 ? "día" : "días"}`}`;
  }
  return (
    <div className="shrink-0 text-right text-[13px] text-muted max-md:text-left">
      Análisis al <b className="font-semibold text-ink">{fechaLarga(referencia)}</b>
      {linea2 && <br />}
      {linea2}
    </div>
  );
}

export function CaseHeader({ thread, runs }: { thread: ThreadOut | null; runs: RunOut[] | null }) {
  const { docs } = useApp();
  let titulo: string;
  let descripcion: string;
  let doc: DocumentOut | undefined;

  if (!thread) {
    titulo = "Nueva consulta";
    descripcion = "Elegí una licitación y una fecha de referencia, o preguntá sobre la normativa de compras públicas.";
  } else if (thread.licitacion_ids.length === 1 && docs.get(thread.licitacion_ids[0])) {
    doc = docs.get(thread.licitacion_ids[0])!;
    titulo = doc.titulo_corto ?? tituloConversacion(thread, docs);
    const resto = doc.objeto?.includes(" - ") ? doc.objeto.split(" - ").slice(1).join(" - ") : doc.objeto;
    descripcion = `Licitación pública ${doc.numero_proceso ?? doc.doc_id}${resto ? `. ${resto}` : ""}`;
  } else if (thread.licitacion_ids.length > 1) {
    titulo = tituloConversacion(thread, docs);
    descripcion = `Comparación de ${thread.licitacion_ids.length} licitaciones: ${thread.licitacion_ids
      .map((id) => docs.get(id)?.numero_proceso ?? id)
      .join(", ")}`;
  } else {
    titulo = tituloConversacion(thread, docs);
    descripcion = "Consulta sobre la normativa de compras públicas";
  }

  return (
    <header className="mb-5 flex items-baseline justify-between gap-4 border-b border-rule pb-3.5 max-md:flex-col max-md:gap-1">
      <div className="min-w-0">
        <h1 className="text-xl font-bold tracking-[-0.01em]">{titulo}</h1>
        <p className="mt-0.5 text-[13px] text-muted">{descripcion}</p>
      </div>
      {doc && (runs === null ? <Placeholder className="h-9 w-48" /> : <Referencia doc={doc} run={ultimoRunCon(runs, doc.doc_id)} />)}
    </header>
  );
}
