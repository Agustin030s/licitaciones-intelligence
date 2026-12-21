"""Dobles de prueba del RAG: embeddings deterministas sin red y PDFs mínimos generados en el momento."""

from __future__ import annotations

import hashlib
import math
from pathlib import Path

from backend.rag.hybrid_retriever import tokenize_es

# Sinónimos que la búsqueda vectorial "entiende" y BM25 no: así los tests muestran
# por qué conviene el híbrido (una paráfrasis sin términos en común con el texto).
_SINONIMOS = {"quejarme": "impugnar", "reclamar": "impugnar", "objetar": "impugnar", "seguro": "garantia"}


class FakeEmbedder:
    """Bolsa de palabras con hashing en `dimension` posiciones, normalizada (coseno)."""

    def __init__(self, model: str = "voyage-4", dimension: int = 1024) -> None:
        self.model = model
        self.dimension = dimension
        self.calls: list[tuple[str, int]] = []  # (input_type, cantidad de textos)

    def _vector(self, texto: str) -> list[float]:
        v = [0.0] * self.dimension
        for token in tokenize_es(texto):
            token = _SINONIMOS.get(token, token)
            raiz = token[:6]  # "impugnar" e "impugnación" comparten raíz
            posicion = int(hashlib.md5(raiz.encode()).hexdigest(), 16) % self.dimension  # noqa: S324
            v[posicion] += 1.0
        norma = math.sqrt(sum(x * x for x in v)) or 1.0
        return [x / norma for x in v]

    async def embed_documents(self, textos: list[str]) -> list[list[float]]:
        self.calls.append(("document", len(textos)))
        return [self._vector(t) for t in textos]

    async def embed_query(self, texto: str) -> list[float]:
        self.calls.append(("query", 1))
        return self._vector(texto)


def _escapar(texto: str) -> str:
    return texto.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def make_pdf(path: Path, paginas: list[str]) -> Path:
    """Escribe un PDF válido con una línea de texto por renglón (Helvetica, ASCII).

    Una página con texto vacío simula una página escaneada (sin capa de texto).
    """
    objetos: list[bytes] = []
    n_paginas = len(paginas)
    kids = " ".join(f"{4 + 2 * i} 0 R" for i in range(n_paginas))
    objetos.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    objetos.append(f"<< /Type /Pages /Kids [{kids}] /Count {n_paginas} >>".encode())
    objetos.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
    for i, texto in enumerate(paginas):
        lineas = [f"({_escapar(linea)}) Tj T*" for linea in texto.splitlines()]
        stream = ("BT /F1 10 Tf 14 TL 50 780 Td " + " ".join(lineas) + " ET").encode("latin-1")
        objetos.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {5 + 2 * i} 0 R "
            "/Resources << /Font << /F1 3 0 R >> >> >>".encode()
        )
        objetos.append(f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"\nendstream")

    salida = bytearray(b"%PDF-1.4\n")
    offsets = []
    for numero, cuerpo in enumerate(objetos, start=1):
        offsets.append(len(salida))
        salida += f"{numero} 0 obj\n".encode() + cuerpo + b"\nendobj\n"
    xref = len(salida)
    salida += f"xref\n0 {len(objetos) + 1}\n0000000000 65535 f \n".encode()
    salida += b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets)
    salida += f"trailer\n<< /Size {len(objetos) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    path.write_bytes(bytes(salida))
    return path
