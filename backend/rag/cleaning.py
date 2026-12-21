"""Limpieza del texto extraído de PDFs oficiales.

Lo que se quita y por qué:
- Encabezados y pies REPETIDOS (membrete del organismo, "IF-2026-...-APN-..." del GDE,
  "Página X de Y"): aparecen en casi todas las páginas, así que no aportan nada a la
  búsqueda y hacen que BM25 iguale chunks que no tienen nada que ver.
- Numeración de página suelta.
- Guiones de corte de línea ("contra-\\ntación" -> "contratación").
- Espacios y saltos de línea redundantes.

Lo que NO se toca: números, porcentajes, artículos ("Art. 78") y mayúsculas.
Son justamente lo que BM25 y el detector de secciones necesitan.
"""

from __future__ import annotations

import re
from collections import Counter

# "Página 3 de 10", "Pág. 3", "- 3 -", "3/10": se quitan en cualquier lugar de la página.
_PAGE_LABEL = re.compile(
    r"^\s*(?:p[áa]g(?:ina)?\.?\s*\d{1,4}(?:\s*(?:de|/)\s*\d{1,4})?|[-–—]\s*\d{1,4}\s*[-–—]|\d{1,4}\s*/\s*\d{1,4})\s*$",
    re.IGNORECASE,
)
# Un número solo en la línea ("3") se quita SOLO en los bordes de la página: en el medio
# puede ser una celda de tabla ("30" días, "5" %) y borrarlo perdería un dato.
_BARE_NUMBER = re.compile(r"^\s*\d{1,4}\s*$")
# Corte de palabra al final de línea: letra + guion + salto + minúscula.
_HYPHEN_BREAK = re.compile(r"(\w)-\n(\s*)([a-záéíóúñü])")
_MULTI_SPACE = re.compile(r"[ \t\u00a0]+")
_MULTI_NEWLINE = re.compile(r"\n{3,}")

# Una línea que aparece en al menos este porcentaje de páginas, en sus primeras o
# últimas N líneas, se considera encabezado o pie.
REPEATED_LINE_RATIO = 0.5
EDGE_LINES = 3
MIN_PAGES_FOR_HEADER_DETECTION = 3


def _normalizar_linea(linea: str) -> str:
    """Clave de comparación: sin dígitos, para que 'Página 3 de 9' y 'Página 4 de 9' coincidan."""
    return re.sub(r"\d+", "#", _MULTI_SPACE.sub(" ", linea).strip().lower())


def detect_repeated_lines(paginas: list[str]) -> set[str]:
    """Claves normalizadas de las líneas que se repiten en los bordes de muchas páginas."""
    if len(paginas) < MIN_PAGES_FOR_HEADER_DETECTION:
        return set()
    conteo: Counter[str] = Counter()
    for texto in paginas:
        lineas = [linea for linea in texto.splitlines() if linea.strip()]
        bordes = lineas[:EDGE_LINES] + lineas[-EDGE_LINES:]
        conteo.update({_normalizar_linea(linea) for linea in bordes})
    umbral = max(2, int(len(paginas) * REPEATED_LINE_RATIO))
    return {clave for clave, n in conteo.items() if n >= umbral and len(clave) > 1}


def clean_page(texto: str, repetidas: set[str] | None = None) -> str:
    """Limpia UNA página. `repetidas` viene de `detect_repeated_lines` sobre todo el documento."""
    repetidas = repetidas or set()
    texto = texto.replace("\r\n", "\n").replace("\r", "\n").replace("\u00ad", "")  # guion blando
    # 1) Fuera encabezados/pies repetidos y rótulos de página ("Página 3 de 10").
    lineas = [
        _MULTI_SPACE.sub(" ", linea).strip()
        for linea in texto.split("\n")
        if _normalizar_linea(linea) not in repetidas and not _PAGE_LABEL.match(linea)
    ]
    # 2) Un número suelto solo se quita si quedó como PRIMERA o ÚLTIMA línea con texto:
    #    ahí es un número de página; en el medio puede ser una celda de tabla.
    no_vacias = [i for i, linea in enumerate(lineas) if linea]
    for i in {no_vacias[0], no_vacias[-1]} if no_vacias else set():
        if _BARE_NUMBER.match(lineas[i]):
            lineas[i] = ""
    texto = "\n".join(lineas)
    texto = _HYPHEN_BREAK.sub(r"\1\3", texto)
    texto = _MULTI_NEWLINE.sub("\n\n", texto)
    return texto.strip()


def clean_document(paginas: list[str]) -> list[str]:
    """Limpia todas las páginas de un documento (detecta encabezados y pies a nivel documento)."""
    repetidas = detect_repeated_lines(paginas)
    return [clean_page(p, repetidas) for p in paginas]
