"""Limpieza, detección de secciones, chunking por tokens y tokenizador BM25."""

from __future__ import annotations

import pytest

from backend.rag.chunking import Chunker, count_tokens, detect_section
from backend.rag.cleaning import clean_document, clean_page, detect_repeated_lines
from backend.rag.hybrid_retriever import tokenize_es
from backend.rag.models import PageText, chunk_id
from backend.tests.conftest import FIXTURES_DIR

PLIEGO = FIXTURES_DIR / "raw" / "pliegos" / "pliego-demo-001.txt"
NORMATIVA = FIXTURES_DIR / "raw" / "normativa" / "reglamento-demo.txt"


def _paginas(path, doc_id: str, doc_type: str = "pliego") -> list[PageText]:  # type: ignore[no-untyped-def]
    crudas = path.read_text(encoding="utf-8").split("\f")
    return [
        PageText(doc_id=doc_id, doc_type=doc_type, source_file=path.name, page=i, text=t)  # type: ignore[arg-type]
        for i, t in enumerate(clean_document(crudas), start=1)
    ]


# --- Limpieza -------------------------------------------------------------------------
def test_quita_encabezados_pies_y_numeracion_repetidos() -> None:
    paginas = clean_document(PLIEGO.read_text(encoding="utf-8").split("\f"))
    for texto in paginas:
        assert "MINISTERIO DE PRUEBA - DIRECCION DE COMPRAS" not in texto
        assert "IF-2026-00000001-APN" not in texto
        assert "Página" not in texto
    assert "CLÁUSULA 4. GARANTÍAS" in paginas[1]


def test_une_palabras_cortadas_por_guion() -> None:
    assert "emitidos por el contratante." in clean_document(PLIEGO.read_text(encoding="utf-8").split("\f"))[2]
    assert clean_page("la contra-\ntación directa") == "la contratación directa"


def test_conserva_numeros_de_tabla_en_el_medio_de_la_pagina() -> None:
    texto = "Plazo en días\n30\nMonto\n5\ncierre"
    assert "\n30\n" in clean_page(texto)


def test_quita_numero_de_pagina_suelto_en_el_borde_y_normaliza_espacios() -> None:
    assert clean_page("12\nTexto   con\t espacios\n\n\n\nfin\n- 12 -") == "Texto con espacios\n\nfin"


def test_no_detecta_repetidos_con_pocas_paginas() -> None:
    assert detect_repeated_lines(["A\nB", "A\nC"]) == set()


# --- Secciones --------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("linea", "esperado"),
    [
        ("ARTÍCULO 73.- IMPUGNACIÓN DEL DICTAMEN", "ARTÍCULO 73.- IMPUGNACIÓN DEL DICTAMEN"),
        ("Art. 78 Clases de garantías", "Art. 78.- Clases de garantías"),
        ("CLÁUSULA 4. GARANTÍAS", "CLÁUSULA 4.- GARANTÍAS"),
        # Encabezado y cuerpo en la misma línea larga (frecuente en PDFs oficiales).
        (
            "ARTÍCULO 73.- IMPUGNACIÓN DEL DICTAMEN. Los interesados podrán impugnar " + "x " * 100,
            "ARTÍCULO 73.- IMPUGNACIÓN DEL DICTAMEN",
        ),
        ("ANEXO II", "ANEXO II"),
        ("PROCEDIMIENTO DE SELECCIÓN", "PROCEDIMIENTO DE SELECCIÓN"),
        ("El oferente deberá acreditar experiencia.", None),
        ("ISO", None),  # muy corto para ser un título
        ("LA PRESENTE LICITACIÓN SE RIGE POR EL REGLAMENTO.", None),  # oración: termina en punto
    ],
)
def test_detect_section(linea: str, esperado: str | None) -> None:
    assert detect_section(linea) == esperado


# --- Chunking --------------------------------------------------------------------------
@pytest.fixture
def chunker() -> Chunker:
    return Chunker(chunk_size=600, chunk_overlap=80)


def test_chunks_no_superan_el_limite_ni_cruzan_paginas(chunker: Chunker) -> None:
    chunks = chunker.chunk_document(_paginas(NORMATIVA, "reglamento-demo", "normativa"))
    assert chunks and all(c.metadata.token_count <= 600 for c in chunks)
    assert all(count_tokens(c.text) == c.metadata.token_count for c in chunks)
    paginas = {c.metadata.page for c in chunks}
    assert paginas == {1, 2}


def test_articulo_largo_se_parte_con_solapamiento_y_encabezado(chunker: Chunker) -> None:
    chunks = [
        c for c in chunker.chunk_document(_paginas(NORMATIVA, "reglamento-demo", "normativa")) if c.metadata.page == 2
    ]
    assert len(chunks) >= 2
    assert all(c.metadata.section and c.metadata.section.startswith("ARTÍCULO 78") for c in chunks)
    assert chunks[1].text.startswith("ARTÍCULO 78")  # la continuación dice de qué artículo es
    # Solapamiento: el final del primer chunk reaparece al comienzo del segundo.
    cola = chunks[0].text[-120:].split(" ", 1)[1][:60]
    assert cola in chunks[1].text


def test_respeta_articulos_y_agrupa_secciones_cortas(chunker: Chunker) -> None:
    chunks = chunker.chunk_document(_paginas(NORMATIVA, "reglamento-demo", "normativa"))
    art73 = next(c for c in chunks if "ARTÍCULO 73" in (c.metadata.section or ""))
    assert "TRES (3) días" in art73.text
    assert "ARTÍCULO 78" not in art73.text  # nunca se mezcla con un artículo de otra página
    # Los títulos sueltos que preceden al artículo no le tapan la etiqueta.
    assert art73.metadata.section is not None and art73.metadata.section.startswith("ARTÍCULO 73")


def test_metadatos_e_ids_estables(chunker: Chunker) -> None:
    paginas = _paginas(PLIEGO, "pliego-demo-001")
    a = chunker.chunk_document(paginas, organismo="Ministerio de Prueba", numero_proceso="99-0001-LPU26")
    b = chunker.chunk_document(paginas, organismo="Ministerio de Prueba", numero_proceso="99-0001-LPU26")
    assert [c.id for c in a] == [c.id for c in b]
    primero = a[0]
    assert primero.id == chunk_id("pliego-demo-001", primero.metadata.page, primero.metadata.chunk_index)
    assert primero.metadata.organismo == "Ministerio de Prueba"
    assert primero.metadata.doc_type == "pliego" and primero.metadata.ingested_ts > 0
    garantias = next(c for c in a if "GARANTÍAS" in (c.metadata.section or ""))
    assert garantias.metadata.page == 2


def test_overlap_invalido() -> None:
    with pytest.raises(ValueError):
        Chunker(chunk_size=100, chunk_overlap=100)


# --- Tokenizador BM25 ----------------------------------------------------------------------
@pytest.mark.parametrize(
    ("texto", "debe_contener"),
    [
        ("Según el Art. 78 del reglamento", {"art_78", "78", "reglamento"}),
        ("el ARTÍCULO 78.- CLASES", {"art_78"}),
        ("artículo N° 73", {"art_73"}),
        ("una garantía del 5% de la oferta", {"5%", "5", "garantia", "oferta"}),
        ("una garantía del 5 % de la oferta", {"5%"}),
        ("multa del 0,5% mensual", {"0,5%"}),
        ("Licitación LPU-12/2026", {"lpu-12/2026", "12", "2026"}),
        ("Decreto 1030/2016", {"decreto", "1030/2016"}),
        ("monto de $ 1.200.000.000", {"1200000000"}),
        ("el año de la contratación", {"año", "contratacion"}),
    ],
)
def test_tokenizador_conserva_numeros_y_codigos(texto: str, debe_contener: set[str]) -> None:
    assert debe_contener <= set(tokenize_es(texto))


def test_tokenizador_quita_stopwords() -> None:
    assert tokenize_es("de la que en el y por") == []
