"""Ingesta de pliegos y normativa al vector store.

Uso:
    python scripts/ingest.py --dry-run     # carga, limpia y chunkea: sin keys, sin embeddings, sin escribir
    python scripts/ingest.py --dry-run --normativa-completa   # ídem, ignorando secciones.csv (comparación)
    python scripts/ingest.py               # sincroniza (solo embebe lo nuevo o modificado)
    python scripts/ingest.py --reindex     # borra y reconstruye (obligatorio si cambiás EMBEDDING_MODEL)
    python scripts/ingest.py --if-needed   # no hace nada si la colección ya tiene chunks (servicio `ingest`)

Códigos de salida: 0 OK, 1 error de configuración o de un servicio, 2 no hay documentos.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.core.config import get_settings
from backend.core.errors import AppError
from backend.core.logging_setup import configure_logging
from backend.rag.indexer import Indexer, IngestReport


def imprimir_reporte(r: IngestReport) -> None:
    modo = "DRY-RUN (sin embeddings ni escritura)" if r.dry_run else ("REINDEX" if r.reindex else "SINCRONIZACIÓN")
    print(f"\n=== Ingesta: {modo} | modelo de embeddings: {r.embedding_model} ===\n")
    print(f"{'doc_id':<34} {'tipo':<9} {'págs':>9} {'chunks':>6} {'tokens':>8} {'máx':>4} {'secc.':>5}  organismo")
    for d in r.indexed:
        paginas = f"{d.indexed_pages}/{d.total_pages}"
        print(
            f"{d.doc_id[:34]:<34} {d.doc_type:<9} {paginas:>9} {d.chunks:>6} {d.tokens:>8} "
            f"{d.max_chunk_tokens:>4} {d.sections_detected:>5}  {(d.organismo or '-')[:40]}"
        )
        if d.sections:
            print(f"{'':<4}{'rango':<11} {'págs':>5} {'chunks':>6} {'tokens':>7}  norma")
            for sec in d.sections:
                marca = "+" if sec.incluida else "-"
                cifras = f"{sec.chunks:>6} {sec.tokens:>7}" if sec.incluida else f"{'—':>6} {'—':>7}"
                rango = f"{sec.desde}-{sec.hasta}"
                print(f"  {marca} {rango:<11} {sec.paginas:>5} {cifras}  {sec.norma}")
        elif d.sample_sections:
            print(f"{'':<36}secciones: {' · '.join(s[:30] for s in d.sample_sections[:3])}")
        if not r.dry_run:
            print(f"{'':<36}embebidos={d.embedded} sin_cambios={d.unchanged} borrados={d.deleted}")
    if r.skipped:
        print("\nSALTEADOS:")
        for d in r.skipped:
            print(f"  - {d.source_file}: {d.skipped_reason}")
    if r.removed_documents:
        print(f"\nQuitados del índice (ya no están en disco): {', '.join(r.removed_documents)}")
    print("\nTotales:", " | ".join(f"{k}={v}" for k, v in r.totals().items()))


async def main(args: argparse.Namespace) -> int:
    settings = get_settings()
    configure_logging(settings.log_level, json_output=False)

    if args.dry_run:
        reporte = await Indexer(settings, use_sections=not args.normativa_completa).run(dry_run=True)
    else:
        # Imports diferidos: el dry-run no necesita las keys ni el cliente de Voyage.
        from backend.rag.embeddings import create_embedder
        from backend.rag.vector_store import create_vector_store

        store = create_vector_store(settings)
        if args.if_needed:
            try:
                await store.ensure(
                    embedding_model=settings.embedding_model, dimension=settings.embedding_dimension, create=False
                )
                if await store.count() > 0:
                    print(f"La colección ya tiene {await store.count()} chunks: no se reindexa (usá --reindex).")
                    return 0
            except AppError:
                pass  # no existe todavía: se indexa
        reporte = await Indexer(settings, store=store, embedder=create_embedder(settings)).run(reindex=args.reindex)

    imprimir_reporte(reporte)
    if not reporte.documents:
        print(f"\nNo hay documentos en {settings.pliegos_dir} ni en {settings.normativa_dir} (ver data/SOURCES.md).")
        # Con --if-needed (servicio ingest del compose) no se corta el arranque: la API levanta
        # igual y /health muestra el vector store vacío. A mano, sí es un error.
        return 0 if args.if_needed else 2
    return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Ingesta de pliegos y normativa (RAG).")
    modo = parser.add_mutually_exclusive_group()
    modo.add_argument("--dry-run", action="store_true", help="Carga, limpia y chunkea sin embeber ni escribir.")
    modo.add_argument("--reindex", action="store_true", help="Borra la colección y reconstruye todo.")
    modo.add_argument("--if-needed", action="store_true", help="No hace nada si la colección ya tiene datos.")
    parser.add_argument(
        "--normativa-completa",
        action="store_true",
        help="Solo con --dry-run: ignora secciones.csv para comparar contra la normativa entera.",
    )
    args = parser.parse_args()
    if args.normativa_completa and not args.dry_run:
        parser.error("--normativa-completa solo se usa con --dry-run (para comparar, sin indexar).")
    return args


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main(parse_args())))
    except AppError as exc:
        print(f"\nERROR ({exc.code}): {exc.message}", file=sys.stderr)
        sys.exit(1)
