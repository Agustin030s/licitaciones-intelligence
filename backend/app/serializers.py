"""Dominio -> esquemas HTTP. Un solo lugar decide qué campos internos ven los clientes."""

from __future__ import annotations

from backend.app.schemas.runs import RunAccepted, RunLinks, RunOut
from backend.app.schemas.threads import ThreadOut
from backend.domain.runs import RunRecord, ThreadRecord
from backend.rag.models import PliegoMetadata

# Arranques genéricos del "objeto" que no dicen nada en una lista ("Servicio de ...").
_ARRANQUES = (
    "servicio de ",
    "adquisición de ",
    "provisión de ",
    "suscripción anual de ",
    "renovación de la ",
    "renovación de ",
)
_MAX_TITULO = 46
_CONECTORES = {"de", "del", "la", "las", "los", "el", "y", "e", "o", "para", "a", "en", "con"}


def titulo_corto(meta: PliegoMetadata) -> str | None:
    """Objeto abreviado + organismo: "Desarrollo de software, Ministerio del Interior".

    Presentación pura y determinista sobre metadata.csv: se corta el objeto en el primer
    " - ", se quita el arranque genérico y se acorta por palabras; del organismo se usa la
    sigla entre paréntesis si la hay ("... (INPI)" -> "INPI").
    """
    if not meta.objeto and not meta.organismo:
        return None
    objeto = (meta.objeto or "").split(" - ", 1)[0].strip()
    for arranque in _ARRANQUES:
        if objeto.lower().startswith(arranque):
            objeto = objeto[len(arranque) :]
            break
    if len(objeto) > _MAX_TITULO:
        palabras = objeto[: objeto.rfind(" ", 0, _MAX_TITULO)].rstrip(" ,;-").split()
        while len(palabras) > 1 and palabras[-1].lower() in _CONECTORES:  # "licencias de…" no
            palabras.pop()
        objeto = " ".join(palabras) + "…"
    objeto = objeto[:1].upper() + objeto[1:]
    organismo = meta.organismo or ""
    if "(" in organismo and organismo.rstrip().endswith(")"):
        nombre, parentesis = organismo.rsplit("(", 1)
        sigla = parentesis.rstrip(") ").strip()
        # Solo si es una sigla ("INPI"); "(Estado Mayor General del Ejército)" no lo es.
        organismo = sigla if sigla.isupper() and " " not in sigla else nombre.strip()
    return ", ".join(p for p in (objeto, organismo) if p)


def thread_out(thread: ThreadRecord) -> ThreadOut:
    return ThreadOut(
        thread_id=thread.thread_id,
        title=thread.title,
        created_at=thread.created_at,
        updated_at=thread.updated_at,
        run_count=thread.run_count,
        last_status=thread.last_status.value if thread.last_status else None,
        licitacion_ids=thread.licitacion_ids,
        first_message=thread.first_message,
    )


def run_out(run: RunRecord) -> RunOut:
    # Nunca se exponen `fault` ni `idempotency_key`: son detalles internos.
    return RunOut.model_validate(run.model_dump(exclude={"fault", "idempotency_key", "resume_decision"}))


def run_links(run_id: str, prefix: str) -> RunLinks:
    base = f"{prefix}/runs/{run_id}"
    return RunLinks(self=base, stream=f"{base}/stream", approval=f"{base}/approval", cancel=f"{base}/cancel")


def run_accepted(run: RunRecord, prefix: str, *, replay: bool) -> RunAccepted:
    return RunAccepted(
        run_id=run.run_id,
        thread_id=run.thread_id,
        status=run.status,
        links=run_links(run.run_id, prefix),
        idempotent_replay=replay,
    )
