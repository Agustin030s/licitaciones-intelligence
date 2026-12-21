"""Números y fechas escritos en texto (formato argentino o inglés), para el grounding.

Los usa:
- el agente de requisitos: un monto o porcentaje extraído por el LLM tiene que
  FIGURAR en el texto del pliego que leyó;
- la validación: cada cifra de la respuesta final tiene que existir en los
  cálculos, los requisitos o una cita textual.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import date

RE_NUMERO = re.compile(r"(?<![\w])-?\d+(?:[.,]\d+)*")
_RE_MILLONES = re.compile(r"\s*(?:millones|millon|mill\.|mm)\b", re.I)
MESES = (
    "enero",
    "febrero",
    "marzo",
    "abril",
    "mayo",
    "junio",
    "julio",
    "agosto",
    "septiembre",
    "octubre",
    "noviembre",
    "diciembre",
)


def interpretaciones(token: str) -> set[float]:
    """Valores posibles de un número escrito.

    '1.234.567,89' y '1,234,567.89' -> 1234567.89; '2,5' -> 2.5;
    '1.200' es ambiguo (mil doscientos o uno coma dos): se devuelven ambas lecturas.
    """
    t = token.strip(".,")
    signo = -1.0 if t.startswith("-") else 1.0
    t = t.lstrip("-")
    if not t:
        return set()
    if "." in t and "," in t:
        decimal = "." if t.rfind(".") > t.rfind(",") else ","
        miles = "," if decimal == "." else "."
        try:
            return {signo * float(t.replace(miles, "").replace(decimal, "."))}
        except ValueError:
            return set()
    for sep in (".", ","):
        if sep in t:
            lecturas: set[float] = set()
            if re.fullmatch(rf"\d{{1,3}}(\{sep}\d{{3}})+", t):
                lecturas.add(signo * float(t.replace(sep, "")))  # separador de miles
            if t.count(sep) == 1:
                lecturas.add(signo * float(t.replace(sep, ".")))  # separador decimal
            return lecturas
    return {signo * float(t)}


def numeros_en(texto: str) -> list[tuple[str, set[float]]]:
    """[(token, lecturas)]. "3.720 millones" agrega la lectura 3.720.000.000."""
    resultado = []
    for m in RE_NUMERO.finditer(texto):
        lecturas = interpretaciones(m.group(0))
        if _RE_MILLONES.match(texto, m.end()):
            lecturas |= {v * 1_000_000 for v in lecturas}
        if lecturas:
            resultado.append((m.group(0), lecturas))
    return resultado


def coincide(valores: Iterable[float], permitidos: Iterable[float]) -> bool:
    """Tolerancia de redondeo: 0,5 % relativo o 0,051 absoluto (1.234,56 ≈ 1.234,6)."""
    permitidos = list(permitidos)
    return any(abs(v - p) <= max(0.051, abs(p) * 0.005) for v in valores for p in permitidos)


def numero_presente(valor: float, texto: str, *, unidad: str | None = None) -> bool:
    """¿El valor figura en el texto? Con `unidad` (regex) tiene que ir seguido de ella.

    Un número chico suelto aparece en cualquier lado (el "03" de una fecha "valida"
    un 3 % inventado): por eso porcentajes y días exigen su unidad al lado.
    """
    for m in RE_NUMERO.finditer(texto):
        lecturas = interpretaciones(m.group(0))
        if _RE_MILLONES.match(texto, m.end()):
            lecturas |= {v * 1_000_000 for v in lecturas}
        if coincide({valor}, lecturas) and (unidad is None or re.match(rf"\s*\)?\s*(?:{unidad})", texto[m.end() :])):
            return True
    return False


UNIDAD_PORCENTAJE = r"%|por ciento"
UNIDAD_DIAS = r"d[ií]as"


def fecha_presente(fecha: date, texto: str) -> bool:
    """¿La fecha figura en el texto (normalizado)? 05/03/2027, 5-3-2027, 5 de marzo de 2027..."""
    d, m, y = fecha.day, fecha.month, fecha.year
    variantes = {
        f"{dd}{sep}{mm}{sep}{yy}"
        for dd in {str(d), f"{d:02d}"}
        for mm in {str(m), f"{m:02d}"}
        for yy in {str(y), str(y)[2:]}
        for sep in "/-."
    }
    variantes |= {f"{dd} de {MESES[m - 1]} de {y}" for dd in {str(d), f"{d:02d}"}}
    variantes.add(fecha.isoformat())
    return any(re.search(rf"(?<!\d){re.escape(v)}(?!\d)", texto) for v in variantes)
