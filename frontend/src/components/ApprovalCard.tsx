// Aprobación humana (HITL). La key vive solo en el estado de este componente mientras se
// escribe: no va a localStorage ni a un estado global, y se borra después de cada envío (ADR 0004).
import { useId, useState, type FormEvent } from "react";
import { api } from "../api/client";
import type { ApprovalDecision, PendingAction, RunOut } from "../api/types";
import { usd } from "../lib/presentacion";
import { AvisoError, boton, cx } from "./ui";

function textos(p: { fase: string | null | undefined; costo?: number | null; umbral?: number | null }) {
  if (p.fase === "accion") {
    return {
      pregunta: "¿Registrar esta licitación como oportunidad comercial?",
      explicacion: "Crea la oportunidad en el CRM y avisa al equipo comercial. Esta acción necesita tu aprobación.",
      aprobar: "Aprobar y registrar",
      aprobada: "Registrada",
    };
  }
  return {
    pregunta: "¿Ejecutar el análisis completo?",
    explicacion: `El costo estimado es ${usd(p.costo)} y supera el umbral de ${usd(p.umbral)}. Si lo rechazás, no se ejecuta ningún agente.`,
    aprobar: "Aprobar y analizar",
    aprobada: "Aprobado",
  };
}

const campo = "h-9 w-full rounded-md border border-rule bg-surface px-2.5 text-[13px] text-ink";

export function ApprovalCard({ runId, pendiente, onDecidido }: { runId: string; pendiente: PendingAction; onDecidido: (run: RunOut) => void }) {
  const [clave, setClave] = useState("");
  const [approver, setApprover] = useState("");
  const [comentario, setComentario] = useState("");
  const [enviando, setEnviando] = useState<null | boolean>(null);
  const [error, setError] = useState<unknown>(null);
  const id = useId();
  const t = textos({ fase: pendiente.fase, costo: pendiente.costo_estimado_usd, umbral: pendiente.umbral_usd });

  async function decidir(approved: boolean, e?: FormEvent) {
    e?.preventDefault();
    setEnviando(approved);
    setError(null);
    try {
      onDecidido(
        await api.aprobar(runId, clave, { approved, approver: approver.trim(), comment: comentario.trim() || undefined }),
      );
    } catch (err) {
      setError(err);
    } finally {
      setClave("");
      setEnviando(null);
    }
  }

  const listo = clave.length > 0 && approver.trim().length >= 2 && enviando === null;

  return (
    <form
      onSubmit={(e) => decidir(true, e)}
      aria-labelledby={`${id}-p`}
      className="mt-3.5 rounded-[10px] border-[1.5px] border-accent bg-accent-soft px-4 py-3.5"
    >
      <div className="flex flex-wrap items-center gap-4">
        <div className="min-w-[16rem] flex-1">
          <b id={`${id}-p`} className="block text-sm font-semibold">
            {t.pregunta}
          </b>
          <span className="text-[13px] text-muted">{t.explicacion}</span>
        </div>
        <button type="button" className={cx(boton.base, boton.secundario)} disabled={!listo} onClick={() => decidir(false)}>
          Rechazar
        </button>
        <button type="submit" className={cx(boton.base, boton.primario)} disabled={!listo}>
          {enviando === true ? "Enviando…" : t.aprobar}
        </button>
      </div>
      <div className="mt-3 grid gap-2 sm:grid-cols-[1fr_1fr_2fr]">
        <label className="text-xs text-muted">
          Quién aprueba
          <input className={campo} value={approver} onChange={(e) => setApprover(e.target.value)} autoComplete="username" required minLength={2} maxLength={80} />
        </label>
        <label className="text-xs text-muted">
          Key de aprobación
          <input className={campo} type="password" value={clave} onChange={(e) => setClave(e.target.value)} autoComplete="off" required aria-describedby={`${id}-k`} />
        </label>
        <label className="text-xs text-muted">
          Comentario (opcional)
          <input className={campo} value={comentario} onChange={(e) => setComentario(e.target.value)} maxLength={500} />
        </label>
      </div>
      <p id={`${id}-k`} className="mt-1 text-xs text-muted">
        La key no se guarda: viaja solo en el header de esta solicitud.
      </p>
      {error != null && (
        <div className="mt-2">
          <AvisoError error={error} titulo="No se pudo registrar la decisión" />
        </div>
      )}
    </form>
  );
}

/** La tarjeta después de decidir: "Registrada" / "Rechazada", quién y cuándo. */
export function ApprovalResult({ decision }: { decision: ApprovalDecision }) {
  const t = textos({ fase: decision.fase });
  const hora = new Date(decision.decided_at).toLocaleString("es-AR", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
  return (
    <div className="mt-3.5 flex flex-wrap items-center gap-x-4 gap-y-1 rounded-[10px] border border-rule bg-surface px-4 py-3">
      <div className="min-w-[14rem] flex-1">
        <b className="block text-sm font-semibold">{t.pregunta}</b>
        <span className="text-[13px] text-muted">
          {decision.approver}, {hora}
          {decision.comment && <> · “{decision.comment}”</>}
        </span>
      </div>
      <span className={cx("rounded-full px-2.5 py-0.5 text-[12.5px] font-semibold", decision.approved ? "bg-ok-soft text-ok" : "bg-neutral-soft text-muted")}>
        {decision.approved ? t.aprobada : "Rechazada"}
      </span>
    </div>
  );
}
