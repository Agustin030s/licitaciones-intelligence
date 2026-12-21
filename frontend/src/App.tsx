// Layout del diseño (docs/design/rediseno-interfaz.html): barra superior y tres columnas
// 272px | conversación | 520px. Menos de 1280px: el visor es un panel lateral que se abre al tocar
// una cita. Menos de 768px: una sola columna y las conversaciones en un menú.
import { useCallback, useEffect, useMemo, useState } from "react";
import { api } from "./api/client";
import type { DocumentOut, RunOut, ThreadOut } from "./api/types";
import { Contexto, type CitaAbierta } from "./components/contexto";
import { Conversacion } from "./components/Conversacion";
import { Sidebar } from "./components/Sidebar";
import { SourceViewer } from "./components/SourceViewer";
import { TopBar } from "./components/TopBar";
import { cx } from "./components/ui";

function usarTema() {
  const [oscuro, setOscuro] = useState(() => document.documentElement.classList.contains("dark"));
  useEffect(() => {
    document.documentElement.classList.toggle("dark", oscuro);
  }, [oscuro]);
  useEffect(() => {
    // Sin una elección guardada, el tema sigue al del sistema (prefers-color-scheme) en vivo.
    const consulta = matchMedia("(prefers-color-scheme: dark)");
    const seguir = (e: MediaQueryListEvent) => {
      try {
        if (!localStorage.getItem("tema")) setOscuro(e.matches);
      } catch {
        setOscuro(e.matches);
      }
    };
    consulta.addEventListener("change", seguir);
    return () => consulta.removeEventListener("change", seguir);
  }, []);
  const alternar = () =>
    setOscuro((o) => {
      try {
        localStorage.setItem("tema", o ? "claro" : "oscuro"); // solo la preferencia visual
      } catch {
        /* modo privado: se ignora */
      }
      return !o;
    });
  return [oscuro, alternar] as const;
}

const threadDelHash = () => /^#\/t\/([\w-]+)$/.exec(location.hash)?.[1] ?? null;

export default function App() {
  const [oscuro, alternarTema] = usarTema();
  const [threads, setThreads] = useState<ThreadOut[] | null>(null);
  const [errorThreads, setErrorThreads] = useState<unknown>(null);
  const [actual, setActual] = useState<ThreadOut | null>(null);
  const [nueva, setNueva] = useState(0); // remonta el chat al pedir "Nueva consulta"
  const [documentos, setDocumentos] = useState<DocumentOut[]>([]);
  const [citaAbierta, setCitaAbierta] = useState<CitaAbierta | null>(null);
  const [menu, setMenu] = useState(false); // < 768px: conversaciones
  const [visor, setVisor] = useState(false); // < 1280px: visor como panel lateral

  const cargarThreads = useCallback(() => {
    api
      .threads()
      .then((ts) => {
        setThreads(ts);
        setErrorThreads(null);
        // El thread elegido se actualiza con su versión nueva (título, licitaciones, estado). Al
        // abrir la app con #/t/<id> (enlace directo), se elige ese.
        setActual((a) => {
          const id = a?.thread_id ?? threadDelHash();
          return id ? (ts.find((t) => t.thread_id === id) ?? a) : a;
        });
      })
      .catch(setErrorThreads);
  }, []);

  useEffect(() => {
    cargarThreads();
    api.documentos().then(setDocumentos).catch(() => setDocumentos([]));
  }, [cargarThreads]);

  const contexto = useMemo(
    () => ({
      docs: new Map(documentos.map((d) => [d.doc_id, d])),
      citaAbierta,
      abrirCita: (run: RunOut, clave: string) => {
        setCitaAbierta({ run, clave });
        setVisor(true);
      },
    }),
    [documentos, citaAbierta],
  );

  const elegir = (t: ThreadOut | null) => {
    history.replaceState(null, "", t ? `#/t/${t.thread_id}` : "#/nueva");
    setActual(t);
    setCitaAbierta(null);
    setVisor(false);
    setMenu(false);
    if (!t) setNueva((n) => n + 1);
  };

  return (
    <Contexto.Provider value={contexto}>
      <div className="grid h-dvh grid-rows-[56px_minmax(0,1fr)] md:grid-cols-[272px_minmax(0,1fr)] xl:grid-cols-[272px_minmax(0,1fr)_520px]">
        <TopBar oscuro={oscuro} onTema={alternarTema} onMenu={() => setMenu(!menu)} />

        {(menu || visor) && (
          <div
            aria-hidden="true"
            className={cx("fixed inset-0 top-14 z-10 bg-[#16212B]/40", menu ? "md:hidden" : "xl:hidden")}
            onClick={() => (setMenu(false), setVisor(false))}
          />
        )}

        <aside className={cx("min-h-0 max-md:fixed max-md:bottom-0 max-md:left-0 max-md:top-14 max-md:z-20 max-md:w-[288px]", !menu && "max-md:hidden")}>
          <Sidebar threads={threads} error={errorThreads} seleccionado={actual?.thread_id ?? null} onSeleccionar={elegir} onNueva={() => elegir(null)} />
        </aside>

        <main className="min-h-0 min-w-0 bg-paper">
          <Conversacion
            key={actual?.thread_id ?? `nueva-${nueva}`}
            thread={actual}
            pliegos={documentos.filter((d) => d.doc_type === "pliego")}
            onThreadCreado={(t) => {
              history.replaceState(null, "", `#/t/${t.thread_id}`);
              setActual(t);
              cargarThreads();
            }}
            onCambio={cargarThreads}
          />
        </main>

        <aside
          aria-label="Visor de fuentes"
          className={cx(
            "min-h-0 border-l border-rule",
            "max-xl:fixed max-xl:bottom-0 max-xl:right-0 max-xl:top-14 max-xl:z-20 max-xl:w-[min(520px,100vw)]",
            !visor && "max-xl:hidden",
          )}
        >
          <SourceViewer
            onCerrar={
              citaAbierta
                ? () => {
                    setCitaAbierta(null);
                    setVisor(false);
                  }
                : undefined
            }
          />
        </aside>
      </div>
    </Contexto.Provider>
  );
}
