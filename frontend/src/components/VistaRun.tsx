// Un turno: la pregunta, el recorrido de los agentes + el dictamen, las aprobaciones (pendiente o
// resueltas) y, si falló, la tarjeta de error con "Reintentar".
//
// Siempre se suscribe al SSE desde el principio: para un run terminado la API repite sus eventos
// y cierra (así se reconstruye el recorrido); para uno activo, sigue en vivo.
import { useEffect, useReducer, useRef, useState } from "react";
import { api } from "../api/client";
import { seguirRun, type EstadoConexion } from "../api/sse";
import { TERMINALES, type RunEvent, type RunOut } from "../api/types";
import { errorClaro } from "../lib/presentacion";
import { estadoInicial, pasosRuta, reducirEvento } from "../lib/timeline";
import { AgentRoute } from "./AgentRoute";
import { ApprovalCard, ApprovalResult } from "./ApprovalCard";
import { Dictamen } from "./Dictamen";
import { boton, cx } from "./ui";

const REFRESCAR = new Set<RunEvent["type"]>(["hitl.required", "run.completed", "run.failed", "run.started"]);

export function VistaRun({
  inicial,
  onCambio,
  onReintentar,
}: {
  inicial: RunOut;
  onCambio: (run: RunOut) => void;
  onReintentar: (run: RunOut) => void;
}) {
  const [run, setRun] = useState(inicial);
  const [ev, dispatch] = useReducer(reducirEvento, estadoInicial);
  const [conexion, setConexion] = useState<EstadoConexion>("conectando");
  const [replicado, setReplicado] = useState(false); // ya llegó la repetición de eventos pasados
  const onCambioRef = useRef(onCambio);
  onCambioRef.current = onCambio;
  const runId = inicial.run_id;

  const actualizar = (r: RunOut) => {
    setRun(r);
    onCambioRef.current(r);
  };

  useEffect(() => {
    const ctrl = new AbortController();
    const refrescar = () =>
      api
        .run(runId)
        .then((r) => {
          if (!ctrl.signal.aborted) {
            setRun(r);
            onCambioRef.current(r);
          }
        })
        .catch(() => undefined);
    void seguirRun(runId, {
      signal: ctrl.signal,
      onEvent: (e) => {
        dispatch(e);
        setReplicado(true);
        // Los eventos traen lo justo; el resultado completo (pausa, informe) está en GET /runs/{id}.
        if (REFRESCAR.has(e.type)) void refrescar();
      },
      onConexion: setConexion,
    });
    return () => ctrl.abort();
  }, [runId]);

  const activo = !TERMINALES.has(run.status);
  const fallo = run.status === "FAILED";
  const pasos = pasosRuta(ev.pasos, { activo, fallo });
  const texto = run.final_answer ?? ev.finalAnswer ?? (ev.borrador || null);
  const enVivo = activo && !run.final_answer && !!ev.borrador;
  const validacion = activo ? null : (run.result?.validation?.passed ?? null);
  const fueraDeAlcance = run.result?.out_of_scope;

  return (
    <div className="mb-7">
      <div className="mb-4 flex justify-end">
        <p className="max-w-[72%] rounded-[12px_12px_2px_12px] bg-accent px-3.5 py-2.5 text-[14.5px] text-on-accent">{run.message}</p>
      </div>

      {conexion === "reconectando" && activo && (
        <p role="status" className="mb-2 text-xs text-muted">
          Se cortó la conexión en vivo; reconectando sin perder eventos…
        </p>
      )}

      {fallo ? (
        <TarjetaFallo run={run} onReintentar={() => onReintentar(run)} />
      ) : (
        <>
          {!fueraDeAlcance && <AgentRoute pasos={pasos} validacion={validacion} cargando={!replicado} />}
          <div className={cx(fueraDeAlcance && "[&>article]:rounded-[10px]")}>
            <Dictamen run={run} texto={texto} enVivo={enVivo} activo={activo} />
          </div>
        </>
      )}

      {run.approvals.map((d, i) => (
        <ApprovalResult key={i} decision={d} />
      ))}
      {run.status === "AWAITING_APPROVAL" && run.pending_action && (
        <ApprovalCard key={run.pending_action.interrupt_id ?? run.pending_action.fase} runId={runId} pendiente={run.pending_action} onDecidido={actualizar} />
      )}
      {run.status === "CANCELLED" && <p className="mt-2 text-[12.5px] text-muted">Consulta cancelada.</p>}
      {activo && run.status !== "AWAITING_APPROVAL" && (
        <div className="mt-2 flex justify-end">
          <button type="button" className={boton.chico} onClick={() => api.cancelar(runId).then(actualizar).catch(() => undefined)}>
            Cancelar
          </button>
        </div>
      )}
    </div>
  );
}

function TarjetaFallo({ run, onReintentar }: { run: RunOut; onReintentar: () => void }) {
  return (
    <section role="alert" className="flex flex-wrap items-center gap-4 rounded-[10px] border border-bad/50 bg-bad-soft px-4 py-3.5">
      <div className="min-w-[16rem] flex-1">
        <b className="block text-sm font-semibold text-bad">No se pudo completar el análisis</b>
        <span className="block text-[13px] text-ink">{errorClaro(run.error)}</span>
        {run.error?.message && <span className="mt-0.5 block text-xs text-muted">Detalle: {run.error.message}</span>}
      </div>
      <button type="button" className={cx(boton.base, boton.primario)} onClick={onReintentar}>
        Reintentar
      </button>
    </section>
  );
}
