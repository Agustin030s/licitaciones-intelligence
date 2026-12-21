"""Evalúa la recuperación contra el golden set: Hit@k, Recall@k, Precision@k y MRR por modo.

Uso:
    python scripts/evaluate_rag.py               # bm25, vector, hybrid e hybrid_rerank contra el índice real
    python scripts/evaluate_rag.py --offline     # solo BM25, chunkeando el corpus en memoria: sin keys ni índice
    python scripts/evaluate_rag.py --modes hybrid --k 5 --out docs/eval_results.md

La unidad de acierto es la PÁGINA (doc_id + número), no el chunk: así el golden set
sigue valiendo aunque cambie el chunking. Escribe un reporte Markdown con el resumen
por modo y el detalle por pregunta (dónde quedó la primera página correcta).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pydantic import BaseModel, Field

from backend.core.config import Settings, get_settings
from backend.core.errors import AppError
from backend.core.logging_setup import configure_logging
from backend.rag.hybrid_retriever import HybridRetriever, SearchMode
from backend.rag.metrics import hit_at_k, page_key, precision_at_k, recall_at_k, reciprocal_rank
from backend.rag.models import SearchFilters

MODOS: tuple[SearchMode, ...] = ("bm25", "vector", "hybrid", "hybrid_rerank")
METRICAS = ("hit", "recall", "precision", "rr")


class PaginaRelevante(BaseModel):
    doc_id: str
    page: int
    evidencia: str = Field(min_length=8, description="Frase textual de la página que contiene la respuesta.")


class PreguntaGolden(BaseModel):
    id: str
    tipo: Literal["exacta", "parafrasis"]
    pregunta: str
    relevantes: list[PaginaRelevante] = Field(min_length=1)
    respuesta_esperada: str
    filtros: SearchFilters | None = None


class GoldenSet(BaseModel):
    version: int
    k: int = 5
    preguntas: list[PreguntaGolden] = Field(min_length=1)


class ResultadoPregunta(BaseModel):
    id: str
    tipo: str
    hit: float
    recall: float
    precision: float
    rr: float
    recuperadas: list[str]


class ResultadoModo(BaseModel):
    modo: str
    preguntas: list[ResultadoPregunta]
    segundos: float

    @property
    def latencia_ms(self) -> float:
        """Latencia promedio por búsqueda (incluye el embedding de la consulta y el rerank)."""
        return 1000 * self.segundos / len(self.preguntas)

    def promedio(self, campo: str, tipo: str | None = None) -> float:
        valores = [getattr(p, campo) for p in self.preguntas if tipo is None or p.tipo == tipo]
        return sum(valores) / len(valores) if valores else 0.0


def _normalizar(texto: str) -> str:
    return " ".join(texto.split()).casefold()


async def verificar_evidencias(golden: GoldenSet, textos: dict[tuple[str, int], str]) -> list[str]:
    """Comprueba que cada página esperada contiene su frase de evidencia (con el texto ya limpio).

    Si una página no se indexó o la limpieza/extracción cambió el texto, el golden set
    dejaría de medir lo que dice medir: mejor enterarse antes de leer las métricas.
    """
    problemas = []
    for q in golden.preguntas:
        for r in q.relevantes:
            texto = textos.get((r.doc_id, r.page))
            if texto is None:
                problemas.append(f"{q.id}: {page_key(r.doc_id, r.page)} no está indexada")
            elif _normalizar(r.evidencia) not in _normalizar(texto):
                problemas.append(f"{q.id}: {page_key(r.doc_id, r.page)} no contiene «{r.evidencia}»")
    return problemas


def cargar_golden(path: Path) -> GoldenSet:
    return GoldenSet.model_validate(json.loads(path.read_text(encoding="utf-8")))


async def evaluar_modo(retriever: HybridRetriever, golden: GoldenSet, modo: SearchMode, k: int) -> ResultadoModo:
    inicio = time.perf_counter()
    resultados = []
    for q in golden.preguntas:
        hits = await retriever.search(q.pregunta, k=k, filters=q.filtros, mode=modo)
        recuperadas = [page_key(h.doc_id, h.page) for h in hits]
        relevantes = [page_key(r.doc_id, r.page) for r in q.relevantes]
        resultados.append(
            ResultadoPregunta(
                id=q.id,
                tipo=q.tipo,
                hit=hit_at_k(recuperadas, relevantes, k),
                recall=recall_at_k(recuperadas, relevantes, k),
                precision=precision_at_k(recuperadas, relevantes, k),
                rr=reciprocal_rank(recuperadas, relevantes, k),
                recuperadas=recuperadas,
            )
        )
    return ResultadoModo(modo=modo, preguntas=resultados, segundos=time.perf_counter() - inicio)


class _SinEmbeddings:
    """Embedder del modo --offline: si algo intenta usarlo, falla con un mensaje claro."""

    model = "offline"
    dimension = 1

    async def embed_documents(self, textos: list[str]) -> list[list[float]]:
        raise RuntimeError("--offline solo evalúa BM25")

    async def embed_query(self, texto: str) -> list[float]:
        raise RuntimeError("--offline solo evalúa BM25")


async def retriever_offline(settings: Settings) -> tuple[HybridRetriever, dict[tuple[str, int], str]]:
    """Chunkea el corpus en memoria (igual que la ingesta) y arma un BM25 sin vectores."""
    from backend.rag.indexer import Indexer, prepare_document
    from backend.rag.loaders import load_corpus
    from backend.rag.vector_store import InMemoryVectorStore

    chunker = Indexer(settings).chunker
    documentos = await load_corpus(
        settings.pliegos_dir,
        settings.normativa_dir,
        settings.pliegos_metadata_path,
        min_chars_per_page=settings.min_chars_per_page,
        sections_path=settings.sections_path,
    )
    store = InMemoryVectorStore()
    await store.ensure(embedding_model="offline", dimension=1, create=True)
    textos: dict[tuple[str, int], str] = {}
    for doc in documentos:
        if not doc.skipped:
            paginas, chunks = prepare_document(doc, chunker)
            await store.upsert(chunks, [[0.0]] * len(chunks))
            textos.update({(p.doc_id, p.page): p.text for p in paginas})
    return HybridRetriever(store, _SinEmbeddings(), settings), textos


async def retriever_real(settings: Settings) -> tuple[HybridRetriever, dict[tuple[str, int], str]]:
    from backend.rag.embeddings import create_embedder
    from backend.rag.registry import DocumentRegistry
    from backend.rag.reranker import VoyageReranker
    from backend.rag.vector_store import create_vector_store

    store = create_vector_store(settings)
    await store.ensure(embedding_model=settings.embedding_model, dimension=settings.embedding_dimension, create=False)
    # El registro guarda el texto limpio de cada página indexada (el mismo que ve el visor de citas).
    registro = DocumentRegistry(settings.registry_dir)
    golden = cargar_golden(settings.golden_set_path)
    textos: dict[tuple[str, int], str] = {}
    for doc_id, page in {(r.doc_id, r.page) for q in golden.preguntas for r in q.relevantes}:
        with contextlib.suppress(AppError):  # una página ausente se informa como "no está indexada"
            textos[(doc_id, page)] = await registro.get_page(doc_id, page)
    # Siempre con el reranker de Voyage, para poder medir hybrid_rerank sea cual sea RETRIEVAL_MODE.
    retriever = HybridRetriever(store, create_embedder(settings), settings, VoyageReranker(settings))
    return retriever, textos


def decidir_modo(resultados: list[ResultadoModo]) -> tuple[str, str]:
    """Regla de decisión acordada (ADR 0008), aplicada sin ajustar parámetros:

    hybrid_rerank queda por defecto si MEJORA Recall@5 y MRR y no EMPEORA ninguna métrica
    (Hit, Recall, Precision, MRR; global y por tipo) respecto del mejor modo sin reranker
    en cada una. Si no, queda el vectorial (BM25 sigue disponible para referencias exactas).
    """
    por_modo = {r.modo: r for r in resultados}
    candidato = por_modo.get("hybrid_rerank")
    otros = [r for r in resultados if r.modo != "hybrid_rerank"]
    if candidato is None or not otros:
        return "vector", "no se midió hybrid_rerank"
    tipos: tuple[str | None, ...] = (None, "exacta", "parafrasis")
    peores = [
        f"{m}{'/' + t if t else ''}"
        for m in METRICAS
        for t in tipos
        if candidato.promedio(m, t) < max(o.promedio(m, t) for o in otros) - 1e-9
    ]
    mejora = all(candidato.promedio(m) > max(o.promedio(m) for o in otros) + 1e-9 for m in ("recall", "rr"))
    if mejora and not peores:
        return "hybrid_rerank", "mejora Recall@5 y MRR y no empeora ninguna métrica"
    motivos = [] if mejora else ["no mejora Recall@5 y MRR"]
    if peores:
        motivos.append(f"empeora: {', '.join(peores)}")
    return "vector", "; ".join(motivos)


def _fmt(valor: float) -> str:
    return f"{valor:.3f}"


def reporte_markdown(
    resultados: list[ResultadoModo], golden: GoldenSet, settings: Settings, k: int, offline: bool
) -> str:
    ahora = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")
    lineas = [
        "# Evaluación de la recuperación (RAG)",
        "",
        f"_Generado por `scripts/evaluate_rag.py` el {ahora}._",
        "",
        "## Configuración",
        "",
        f"- Golden set: `{settings.golden_set_path.relative_to(settings.data_dir.parent)}` "
        f"(v{golden.version}, {len(golden.preguntas)} preguntas: "
        f"{sum(q.tipo == 'exacta' for q in golden.preguntas)} exactas, "
        f"{sum(q.tipo == 'parafrasis' for q in golden.preguntas)} paráfrasis).",
        f"- k = {k}. Unidad de acierto: la página (`doc_id p.N`).",
        f"- Embeddings: {'— (modo --offline, solo BM25)' if offline else settings.embedding_model}. "
        f"Chunks de {settings.chunk_size_tokens} tokens con {settings.chunk_overlap_tokens} de solapamiento.",
        f"- Cada recuperador trae {settings.retrieval_fetch_k} candidatos. Híbrido: RRF (c=60) con pesos "
        f"bm25/vector = {settings.hybrid_weights}. Híbrido + reranker: los {settings.rerank_candidates} mejores "
        f"de la fusión pasan por `{settings.rerank_model}` (Voyage), que devuelve {k}.",
        "",
        "## Resumen",
        "",
        f"| Modo | Hit@{k} | Recall@{k} | Precision@{k} | MRR | Latencia promedio por búsqueda |",
        "|---|---|---|---|---|---|",
    ]
    for r in resultados:
        lineas.append(
            f"| {r.modo} | {_fmt(r.promedio('hit'))} | {_fmt(r.promedio('recall'))} | "
            f"{_fmt(r.promedio('precision'))} | {_fmt(r.promedio('rr'))} | {r.latencia_ms:.0f} ms |"
        )
    lineas += [
        "",
        "### Por tipo de pregunta",
        "",
        f"| Modo | Tipo | Hit@{k} | Recall@{k} | Precision@{k} | MRR |",
        "|---|---|---|---|---|---|",
    ]
    for r in resultados:
        for tipo in ("exacta", "parafrasis"):
            lineas.append(
                f"| {r.modo} | {tipo} | {_fmt(r.promedio('hit', tipo))} | {_fmt(r.promedio('recall', tipo))} | "
                f"{_fmt(r.promedio('precision', tipo))} | {_fmt(r.promedio('rr', tipo))} |"
            )
    if any(r.modo == "hybrid_rerank" for r in resultados):
        modo, motivo = decidir_modo(resultados)
        lineas += [
            "",
            "## Decisión: modo de recuperación por defecto",
            "",
            "Regla acordada antes de medir: `hybrid_rerank` queda por defecto solo si **mejora Recall@5 y MRR** "
            "y **no empeora ninguna métrica** (Hit, Recall, Precision y MRR, en total y por tipo de pregunta) "
            "respecto del mejor de los otros modos. Si no, queda el vectorial, y BM25 se ofrece aparte como "
            "herramienta para referencias exactas. No se ajustan pesos ni parámetros contra este golden set.",
            "",
            f"**Resultado: `RETRIEVAL_MODE={modo}`** ({motivo}).",
            "",
            "**Por qué el híbrido sin reranker rinde menos que el vectorial.** La fusión RRF (c=60, 20 candidatos "
            "por lista) premia a un chunk que aparece en las dos listas más que al primer puesto de una sola: el "
            "puesto 1 de una lista aporta 0,5/61 ≈ 0,0082, y un chunk en el puesto 20 de ambas, 2 × 0,5/80 = "
            "0,0125. En las paráfrasis BM25 no encuentra la página correcta y devuelve ruido temático (cláusulas "
            "de garantía de los 12 pliegos) que también aparece más abajo en la lista vectorial: ese ruido suma "
            "en las dos y desplaza al acierto del vectorial. Ver el análisis completo en "
            "`docs/adr/0008-corpus-normativo.md`.",
        ]
    lineas += [
        "",
        "- **Hit@k**: la pregunta tiene al menos una página correcta en el top-k.",
        "- **Recall@k**: proporción de las páginas relevantes que aparecen en el top-k.",
        "- **Precision@k**: chunks del top-k que vienen de una página relevante, dividido k.",
        "- **MRR**: promedio de 1/posición de la primera página correcta.",
        "",
        "## Detalle por pregunta",
        "",
        "Posición de la primera página correcta en el top-k (— = no apareció).",
        "",
        "| Pregunta | Tipo | " + " | ".join(r.modo for r in resultados) + " |",
        "|---|---|" + "---|" * len(resultados),
    ]
    for i, q in enumerate(golden.preguntas):
        celdas = []
        for r in resultados:
            rr = r.preguntas[i].rr
            celdas.append(str(round(1 / rr)) if rr else "—")
        texto = q.pregunta if len(q.pregunta) <= 90 else q.pregunta[:87] + "..."
        lineas.append(f"| {q.id}: {texto} | {q.tipo} | " + " | ".join(celdas) + " |")
    lineas += ["", "## Páginas esperadas y evidencia", ""]
    for q in golden.preguntas:
        lineas.append(f"- **{q.id}** ({q.tipo}): {q.pregunta}")
        for rel in q.relevantes:
            lineas.append(f"  - `{page_key(rel.doc_id, rel.page)}`: «{rel.evidencia}»")
        lineas.append(f"  - Respuesta esperada: {q.respuesta_esperada}")
    return "\n".join(lineas) + "\n"


def _escribir(path: Path, texto: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(texto, encoding="utf-8")


async def main(args: argparse.Namespace) -> int:
    settings = get_settings()
    configure_logging(settings.log_level, json_output=False)
    golden = cargar_golden(settings.golden_set_path)
    k = args.k or golden.k
    modos: list[SearchMode] = ["bm25"] if args.offline else args.modes

    retriever, textos = await (retriever_offline(settings) if args.offline else retriever_real(settings))
    await retriever.bm25_index()  # se construye antes de medir, para no cargarle ese tiempo al primer modo
    problemas = await verificar_evidencias(golden, textos)
    total = sum(len(q.relevantes) for q in golden.preguntas)
    print(f"Evidencias del golden set: {total - len(problemas)}/{total} páginas contienen su respuesta.")
    for problema in problemas:
        print(f"  ✗ {problema}")
    resultados = [await evaluar_modo(retriever, golden, modo, k) for modo in modos]

    for r in resultados:
        print(
            f"{r.modo:<13} Hit@{k}={_fmt(r.promedio('hit'))} Recall@{k}={_fmt(r.promedio('recall'))} "
            f"Precision@{k}={_fmt(r.promedio('precision'))} MRR={_fmt(r.promedio('rr'))} "
            f"({r.latencia_ms:.0f} ms/búsqueda)"
        )
    if not args.offline:
        modo, motivo = decidir_modo(resultados)
        print(f"\nRegla de decisión -> modo por defecto: {modo} ({motivo})")
    out = Path(args.out)
    texto = reporte_markdown(resultados, golden, settings, k, args.offline)
    await asyncio.to_thread(_escribir, out, texto)
    print(f"\nReporte: {out}")
    return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Evalúa la recuperación contra el golden set.")
    parser.add_argument("--offline", action="store_true", help="Solo BM25, sin keys ni índice (chunkea en memoria).")
    parser.add_argument(
        "--modes",
        type=lambda v: [m.strip() for m in v.split(",")],
        default=list(MODOS),
        help="Modos separados por coma: bm25,vector,hybrid.",
    )
    parser.add_argument("--k", type=int, default=None, help="Top-k (por defecto, el del golden set).")
    parser.add_argument("--out", default="docs/eval_results.md", help="Archivo Markdown de salida.")
    args = parser.parse_args()
    invalidos = set(args.modes) - set(MODOS)
    if invalidos:
        parser.error(f"modos inválidos: {sorted(invalidos)}")
    return args


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main(parse_args())))
    except AppError as exc:
        print(f"\nERROR ({exc.code}): {exc.message}", file=sys.stderr)
        sys.exit(1)
