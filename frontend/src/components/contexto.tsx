// Estado compartido de la pantalla: los documentos indexados (para etiquetas y títulos) y la
// cita que está abierta en el visor. Evita pasar lo mismo por cinco niveles de props.
import { createContext, useContext } from "react";
import type { DocumentOut, RunOut } from "../api/types";

export interface CitaAbierta {
  run: RunOut;
  clave: string;
}

export interface ContextoApp {
  docs: Map<string, DocumentOut>;
  citaAbierta: CitaAbierta | null;
  abrirCita: (run: RunOut, clave: string) => void;
}

export const Contexto = createContext<ContextoApp>({
  docs: new Map(),
  citaAbierta: null,
  abrirCita: () => undefined,
});

export const useApp = () => useContext(Contexto);
