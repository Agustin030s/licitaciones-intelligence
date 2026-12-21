// El resumen del dictamen: un markdown mínimo (párrafos, viñetas, negritas) con las citas como
// CitationChip. Se arma con elementos de React, nunca con innerHTML: el texto del LLM no puede
// inyectar HTML.
import { Fragment, type ReactNode } from "react";
import type { RunOut } from "../api/types";
import { claveCita, clavePortal, partirCitas } from "../lib/citas";
import { etiquetaCita } from "../lib/presentacion";
import { useApp } from "./contexto";
import { cx } from "./ui";

export function CitationChip({ run, clave, children }: { run: RunOut; clave: string; children: ReactNode }) {
  const { citaAbierta, abrirCita } = useApp();
  const activa = citaAbierta?.run.run_id === run.run_id && citaAbierta.clave === clave;
  return (
    <button
      type="button"
      onClick={() => abrirCita(run, clave)}
      aria-pressed={activa}
      className={cx(
        "mx-0.5 inline-block rounded px-[5px] align-[1px] text-[11.5px] font-semibold leading-[1.5]",
        activa ? "bg-marker text-[#16212B] outline-[1.5px] outline-marker-edge outline-solid" : "bg-accent-soft text-accent hover:brightness-95",
      )}
    >
      {children}
    </button>
  );
}

function enLinea(texto: string, run: RunOut, docs: ReturnType<typeof useApp>["docs"], clave: string): ReactNode[] {
  return partirCitas(texto).map((t, i) => {
    const k = `${clave}-${i}`;
    if (t.tipo === "cita") {
      return (
        <CitationChip key={k} run={run} clave={claveCita(t.docId, t.page)}>
          {etiquetaCita(t.docId, t.page, docs)}
        </CitationChip>
      );
    }
    if (t.tipo === "portal") {
      return (
        <CitationChip key={k} run={run} clave={clavePortal(t.proceso)}>
          COMPR.AR {t.proceso}
        </CitationChip>
      );
    }
    return t.texto.split(/(\*\*[^*]+\*\*)/g).map((p, j) =>
      p.startsWith("**") && p.endsWith("**") && p.length > 4 ? (
        <strong key={`${k}-${j}`} className="font-semibold">
          {p.slice(2, -2)}
        </strong>
      ) : (
        <Fragment key={`${k}-${j}`}>{p}</Fragment>
      ),
    );
  });
}

const VINETA = /^\s*(?:[-*•]|\d+[.)])\s+/;

type Trozo = { tipo: "linea"; texto: string } | { tipo: "lista"; ordenada: boolean; items: string[] };

/** Agrupa las líneas de un bloque: las viñetas seguidas forman una lista; el resto, líneas. */
function trozos(lineas: string[]): Trozo[] {
  const salida: Trozo[] = [];
  for (const l of lineas) {
    if (VINETA.test(l)) {
      const ordenada = /^\s*\d/.test(l);
      const ultimo = salida.at(-1);
      if (ultimo?.tipo === "lista" && ultimo.ordenada === ordenada) ultimo.items.push(l.replace(VINETA, ""));
      else salida.push({ tipo: "lista", ordenada, items: [l.replace(VINETA, "")] });
    } else {
      salida.push({ tipo: "linea", texto: l });
    }
  }
  return salida;
}

export function Respuesta({ texto, run }: { texto: string; run: RunOut }) {
  const { docs } = useApp();
  return (
    <div className="space-y-2.5">
      {texto.split(/\n{2,}/).map((bloque, i) => {
        const lineas = bloque.split("\n").filter((l) => l.trim());
        return trozos(lineas).map((t, j) => {
          const k = `${i}-${j}`;
          if (t.tipo === "lista") {
            const Lista = t.ordenada ? "ol" : "ul";
            return (
              <Lista key={k} className={cx("space-y-1 pl-5", t.ordenada ? "list-decimal" : "list-disc")}>
                {t.items.map((item, n) => (
                  <li key={n}>{enLinea(item, run, docs, `${k}-${n}`)}</li>
                ))}
              </Lista>
            );
          }
          const titulo = /^#{1,4}\s+/.exec(t.texto);
          return (
            <p key={k} className={titulo ? "font-semibold" : undefined}>
              {enLinea(titulo ? t.texto.slice(titulo[0].length) : t.texto, run, docs, k)}
            </p>
          );
        });
      })}
    </div>
  );
}
