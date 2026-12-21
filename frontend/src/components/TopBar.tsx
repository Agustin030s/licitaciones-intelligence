// Barra superior: marca, estado de la API (/health), "Ver trazas" (Phoenix) y el selector de tema.
import { useEffect, useState } from "react";
import { api } from "../api/client";
import type { HealthOut } from "../api/types";
import { boton, cx, PHOENIX_URL } from "./ui";

function EstadoApi() {
  const [salud, setSalud] = useState<HealthOut | null>(null);
  const [caida, setCaida] = useState(false);
  useEffect(() => {
    let vigente = true;
    const consultar = () =>
      api
        .health()
        .then((h) => vigente && (setSalud(h), setCaida(false)))
        .catch(() => vigente && setCaida(true));
    void consultar();
    const t = setInterval(consultar, 30_000);
    return () => {
      vigente = false;
      clearInterval(t);
    };
  }, []);
  const estado = caida ? "down" : salud?.status;
  const texto = estado === "ok" ? "Sistema operativo" : estado === "degraded" ? "Sistema degradado" : estado === "down" ? "Sin conexión con la API" : "Verificando…";
  const color = estado === "ok" ? "bg-ok" : estado === "degraded" ? "bg-unk" : estado === "down" ? "bg-bad" : "bg-faint";
  const caidos = salud ? Object.entries(salud.components).filter(([, c]) => c.status === "down").map(([k]) => k) : [];
  return (
    <span role="status" className="flex items-center gap-1.5 text-[13px] text-muted" title={caidos.length ? `Caídos: ${caidos.join(", ")}` : undefined}>
      <span aria-hidden="true" className={cx("size-2 rounded-full", color)} />
      <span className="max-sm:sr-only">{texto}</span>
    </span>
  );
}

export function TopBar({ oscuro, onTema, onMenu }: { oscuro: boolean; onTema: () => void; onMenu: () => void }) {
  return (
    <header className="col-span-full flex h-14 items-center gap-4 border-b border-rule bg-surface px-5 max-md:gap-2 max-md:px-3">
      <button type="button" className={cx(boton.chico, "md:hidden")} onClick={onMenu} aria-label="Abrir conversaciones">
        ☰
      </button>
      <div className="flex min-w-0 items-center gap-2.5">
        <div aria-hidden="true" className="grid size-7 shrink-0 place-items-center rounded-full border-2 border-accent text-xs font-bold text-accent">
          AT
        </div>
        <p className="truncate">
          <b className="text-[15px] font-bold">Analista de Licitaciones</b>{" "}
          <span className="text-[13px] text-muted max-sm:hidden">Andes Tecnología S.A.</span>
        </p>
      </div>
      <div className="flex-1" />
      <EstadoApi />
      <a className={cx(boton.chico, "max-sm:hidden")} href={PHOENIX_URL} target="_blank" rel="noreferrer">
        Ver trazas
      </a>
      <button type="button" className={boton.chico} onClick={onTema} aria-pressed={oscuro}>
        {oscuro ? "Modo claro" : "Modo oscuro"}
      </button>
    </header>
  );
}
