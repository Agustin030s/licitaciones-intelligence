"""Rangos de páginas de la normativa (secciones.csv), encabezados de contexto, metadata.csv extendido y métricas."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from backend.core.config import PROJECT_ROOT, Settings
from backend.rag.chunking import Chunker
from backend.rag.indexer import Indexer
from backend.rag.loaders import load_document, load_normativa_sections, load_pliegos_metadata
from backend.rag.metrics import hit_at_k, page_key, precision_at_k, recall_at_k, reciprocal_rank
from backend.rag.models import PageText, SearchFilters
from backend.tests.rag_fakes import make_pdf

ENCABEZADO = "doc_id,norma,desde,hasta,incluir,nota\n"


def _compendio(tmp_path: Path) -> Path:
    """Un 'compendio' de 6 páginas: dos normas con un ARTÍCULO 5 cada una, y relleno."""
    paginas = [
        "INDICE GENERAL DEL COMPENDIO de contrataciones",
        "DECRETO 900/2020 Reglamento de prueba ARTICULO 5.- GARANTIAS. La garantia de oferta es del 5 por ciento.",
        "ARTICULO 6.- PLAZOS. Las ofertas se mantienen sesenta dias corridos desde la apertura de sobres.",
        "COMUNICACION GENERAL 1/2020 sobre pasajes aereos y combustible para vehiculos oficiales del Estado.",
        "PLIEGO UNICO DE PRUEBA ARTICULO 5.- FORMAS DE GARANTIA. Puede constituirse con poliza de seguro de caucion.",
        "COMUNICACION GENERAL 2/2020 sobre provision de agua potable y dispensers en oficinas publicas.",
    ]
    return make_pdf(tmp_path / "compendio-demo.pdf", paginas)


async def _secciones(tmp_path: Path, filas: str) -> Path:
    path = tmp_path / "secciones.csv"
    path.write_text(ENCABEZADO + filas, encoding="utf-8")
    return path


# --- secciones.csv ------------------------------------------------------------------------
async def test_secciones_valida_y_ordena(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    path = await _secciones(
        tmp_path,
        "compendio-demo,Pliego Único,5,5,sí,\n"
        "compendio-demo,Decreto 900/2020,2,3,si,reglamento\n"
        "compendio-demo,Comunicaciones,4,4,no,ruido\n"
        "compendio-demo,Rango invertido,9,7,si,\n"
        "Mal ID,Algo,1,2,si,\n",
    )
    secciones = (await load_normativa_sections(path))["compendio-demo"]
    assert [(s.norma, s.incluir) for s in secciones] == [
        ("Decreto 900/2020", True),
        ("Comunicaciones", False),
        ("Pliego Único", True),
    ]
    assert list(secciones[0].paginas) == [2, 3]
    assert caplog.text.count("ignorada") == 2


async def test_secciones_superpuestas_es_error(tmp_path: Path) -> None:
    path = await _secciones(tmp_path, "compendio-demo,Norma A,2,4,si,\ncompendio-demo,Norma B,4,5,si,\n")
    with pytest.raises(ValueError, match="se pisan"):
        await load_normativa_sections(path)


async def test_sin_archivo_de_secciones(tmp_path: Path) -> None:
    assert await load_normativa_sections(None) == {}
    assert await load_normativa_sections(tmp_path / "no-existe.csv") == {}


async def test_documento_por_rangos_conserva_numeracion(tmp_path: Path) -> None:
    pdf = _compendio(tmp_path)
    path = await _secciones(
        tmp_path,
        "compendio-demo,Decreto 900/2020,2,3,si,\ncompendio-demo,Pliego Único,5,5,si,\ncompendio-demo,Ruido,6,6,no,\n",
    )
    secciones = (await load_normativa_sections(path))["compendio-demo"]
    doc = await load_document(pdf, "normativa", min_chars_per_page=20, sections=secciones)
    assert doc.total_pages == 6
    assert [(p.page, p.norma) for p in doc.pages] == [
        (2, "Decreto 900/2020"),
        (3, "Decreto 900/2020"),
        (5, "Pliego Único"),
    ]
    assert [s.norma for s in doc.excluded_sections] == ["Ruido"]


async def test_todas_las_secciones_excluidas_saltea(tmp_path: Path) -> None:
    pdf = _compendio(tmp_path)
    secciones = (
        await load_normativa_sections(await _secciones(tmp_path, "compendio-demo,Todo el compendio,1,6,no,\n"))
    )["compendio-demo"]
    doc = await load_document(pdf, "normativa", min_chars_per_page=20, sections=secciones)
    assert doc.skipped and "incluir=no" in (doc.skipped_reason or "")


async def test_ingesta_reporta_rangos(make_settings: Callable[..., Settings], tmp_path: Path) -> None:
    datos = tmp_path / "data"
    (datos / "raw" / "pliegos").mkdir(parents=True)
    (datos / "raw" / "normativa").mkdir(parents=True)
    _compendio(datos / "raw" / "normativa")
    await _secciones(
        datos / "raw" / "normativa",
        "compendio-demo,Decreto 900/2020,2,3,si,\ncompendio-demo,Pliego Único,5,5,si,\ncompendio-demo,Ruido,4,4,no,\n",
    )
    settings = make_settings(data_dir=datos, min_chars_per_page=20)

    reporte = await Indexer(settings).run(dry_run=True)
    doc = reporte.indexed[0]
    assert doc.indexed_pages == 3 and doc.total_pages == 6
    assert [(s.norma, s.incluida, s.paginas) for s in doc.sections] == [
        ("Decreto 900/2020", True, 2),
        ("Ruido", False, 1),
        ("Pliego Único", True, 1),
    ]
    assert sum(s.chunks for s in doc.sections) == doc.chunks

    completo = await Indexer(settings, use_sections=False).run(dry_run=True)
    assert completo.indexed[0].indexed_pages == 6 and completo.indexed[0].sections == []


# --- Encabezados de contexto -----------------------------------------------------------------
def _pagina(page: int, texto: str, norma: str | None = None, doc_type: str = "normativa") -> PageText:
    return PageText(doc_id="doc-demo", doc_type=doc_type, source_file="x.pdf", page=page, text=texto, norma=norma)  # type: ignore[arg-type]


def test_prefijo_de_norma_y_corte_de_seccion_entre_rangos() -> None:
    chunker = Chunker()
    chunks = chunker.chunk_document(
        [
            _pagina(2, "ARTÍCULO 5.- GARANTÍAS\nLa garantía de oferta es del 5%.", "Decreto 900/2020"),
            _pagina(3, "y se devuelve al finalizar.", "Decreto 900/2020"),
            _pagina(5, "texto sin encabezado propio", "Pliego Único"),
        ]
    )
    assert chunks[0].text.startswith("[Decreto 900/2020]\nARTÍCULO 5")
    assert chunks[0].metadata.norma == "Decreto 900/2020"
    # La p.3 continúa el artículo 5 del decreto (páginas contiguas, misma norma)...
    assert chunks[1].metadata.section == "ARTÍCULO 5.- GARANTÍAS"
    # ...pero la p.5 es otra norma tras un salto de rango: no hereda la sección.
    assert chunks[2].metadata.section is None and chunks[2].text.startswith("[Pliego Único]\n")


def test_prefijo_de_pliego_con_organismo_y_proceso() -> None:
    chunks = Chunker().chunk_document(
        [_pagina(1, "CLÁUSULA 1.- OBJETO\nMesa de ayuda.", doc_type="pliego")],
        organismo="ANSES",
        numero_proceso="63-0003-LPU25",
    )
    assert chunks[0].text.startswith("[ANSES · 63-0003-LPU25]\n")


def test_el_prefijo_no_hace_pasar_el_limite() -> None:
    largo = "ARTÍCULO 9.- PENALIDADES\n" + " ".join(f"La multa número {i} se aplica por mora." for i in range(400))
    chunks = Chunker(chunk_size=200, chunk_overlap=20).chunk_document(
        [_pagina(1, largo, "Una norma con un nombre bastante largo 123/2020")]
    )
    assert len(chunks) > 3 and all(c.metadata.token_count <= 200 for c in chunks)


def test_filtro_por_norma() -> None:
    meta = {"doc_type": "normativa", "doc_id": "compendio-onc-2023", "norma": "Decreto 1030/2016"}
    assert SearchFilters(norma="Decreto 1030/2016").matches(meta)
    assert not SearchFilters(norma="PUByCG (T.O. 2023)").matches(meta)
    assert SearchFilters(norma="X").cache_key == (None, None, "X")


# --- metadata.csv con columnas extra ---------------------------------------------------------
async def test_metadata_csv_columnas_extra_por_nombre(tmp_path: Path) -> None:
    csv = tmp_path / "metadata.csv"
    csv.write_text(
        "estado,id,organismo,numero_proceso,monto_estimado,moneda,monto_adjudicado,garantia_oferta_pct,"
        "fecha_descarga,columna_nueva\n"
        "Adjudicado,pliego-pna-2025-39-0019,Prefectura,39-0019-LPU25,,USD+ARS,"
        '"13361.67 USD + 206315000.00 ARS",,2026-12-19,x\n',
        encoding="utf-8",
    )
    meta = (await load_pliegos_metadata(csv))["pliego-pna-2025-39-0019"]
    assert meta.estado == "Adjudicado" and meta.moneda == "USD+ARS"
    assert meta.monto_estimado is None and meta.garantia_oferta_pct is None
    assert meta.monto_adjudicado == "13361.67 USD + 206315000.00 ARS"
    assert str(meta.fecha_descarga) == "2026-12-19"


# --- Métricas y golden set --------------------------------------------------------------------
def test_metricas_por_pagina() -> None:
    relevantes = [page_key("d", 3), page_key("d", 4)]
    recuperadas = ["d p.1", "d p.3", "d p.3", "e p.4", "d p.9"]
    assert hit_at_k(recuperadas, relevantes, 5) == 1.0
    assert recall_at_k(recuperadas, relevantes, 5) == 0.5  # 2 chunks de la p.3 = una página
    assert precision_at_k(recuperadas, relevantes, 5) == pytest.approx(0.4)
    assert reciprocal_rank(recuperadas, relevantes, 5) == 0.5
    assert reciprocal_rank(recuperadas, relevantes, 1) == 0.0
    assert recall_at_k(recuperadas, [], 5) == 0.0
    with pytest.raises(ValueError):
        hit_at_k(recuperadas, relevantes, 0)


def test_golden_set_es_valido() -> None:
    """El golden set versionado respeta el esquema que usa scripts/evaluate_rag.py."""
    datos = json.loads((PROJECT_ROOT / "data" / "eval" / "golden_set.json").read_text(encoding="utf-8"))
    preguntas = datos["preguntas"]
    assert len(preguntas) >= 10
    assert len({q["id"] for q in preguntas}) == len(preguntas)
    assert {q["tipo"] for q in preguntas} == {"exacta", "parafrasis"}
    assert all(q["relevantes"] and all(r["page"] >= 1 for r in q["relevantes"]) for q in preguntas)


def _resultado(modo: str, por_tipo: dict[str, tuple[float, float, float, float]]) -> Any:
    from scripts.evaluate_rag import ResultadoModo, ResultadoPregunta

    preguntas = [
        ResultadoPregunta(id=f"{tipo}{i}", tipo=tipo, hit=h, recall=r, precision=p, rr=rr, recuperadas=[])
        for tipo, (h, r, p, rr) in por_tipo.items()
        for i in range(2)
    ]
    return ResultadoModo(modo=modo, preguntas=preguntas, segundos=1.0)


def test_regla_de_decision_del_modo_por_defecto() -> None:
    from scripts.evaluate_rag import decidir_modo

    vector = _resultado("vector", {"exacta": (1, 1, 0.3, 0.8), "parafrasis": (1, 0.8, 0.2, 0.6)})
    mejor = _resultado("hybrid_rerank", {"exacta": (1, 1, 0.4, 0.9), "parafrasis": (1, 0.9, 0.3, 0.7)})
    assert decidir_modo([vector, mejor])[0] == "hybrid_rerank"
    # Mejora el total pero empeora la precisión en las exactas: no alcanza.
    mixto = _resultado("hybrid_rerank", {"exacta": (1, 1, 0.2, 0.9), "parafrasis": (1, 0.9, 0.5, 0.7)})
    modo, motivo = decidir_modo([vector, mixto])
    assert modo == "vector" and "precision/exacta" in motivo
    igual = _resultado("hybrid_rerank", {"exacta": (1, 1, 0.3, 0.8), "parafrasis": (1, 0.8, 0.2, 0.6)})
    assert decidir_modo([vector, igual]) == ("vector", "no mejora Recall@5 y MRR")
