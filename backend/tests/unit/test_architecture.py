"""Reglas de capas (docs/architecture.md), verificadas sobre los imports reales del código.

Un test y no solo documentación: si alguien hace que la API importe LangGraph o
que una herramienta importe el grafo, la suite falla.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[2]

# capa -> prefijos de módulos que NO puede importar
PROHIBIDOS: dict[str, tuple[str, ...]] = {
    "domain": (
        "backend.core",
        "backend.app",
        "backend.agents",
        "backend.rag",
        "backend.tools",
        "backend.services",
        "backend.worker",
        "langchain",
        "langgraph",
        "fastapi",
        "redis",
    ),
    "core": ("backend.app", "backend.agents", "backend.rag", "backend.tools", "backend.services", "backend.worker"),
    "app": ("langgraph", "backend.agents", "backend.worker"),  # la API no conoce LangGraph
    "agents": ("fastapi", "starlette", "backend.app", "backend.worker", "backend.services"),
    "tools": ("langgraph", "backend.agents", "backend.app", "backend.worker"),  # las herramientas no conocen el grafo
    "rag": ("backend.agents", "backend.app", "backend.services", "backend.worker", "fastapi"),
    "services": ("fastapi", "starlette", "backend.app", "backend.worker"),
    "worker": ("fastapi", "starlette", "backend.app"),  # el worker no depende de la capa HTTP
}


def _imports(archivo: Path) -> set[str]:
    arbol = ast.parse(archivo.read_text(encoding="utf-8"))
    modulos: set[str] = set()
    for nodo in ast.walk(arbol):
        if isinstance(nodo, ast.Import):
            modulos.update(alias.name for alias in nodo.names)
        elif isinstance(nodo, ast.ImportFrom) and nodo.module and nodo.level == 0:
            modulos.add(nodo.module)
    return modulos


@pytest.mark.parametrize("capa", sorted(PROHIBIDOS))
def test_reglas_de_dependencia(capa: str) -> None:
    violaciones = []
    for archivo in (BACKEND / capa).rglob("*.py"):
        for modulo in _imports(archivo):
            if any(modulo == p or modulo.startswith(p + ".") for p in PROHIBIDOS[capa]):
                violaciones.append(f"{archivo.relative_to(BACKEND)} importa {modulo}")
    assert not violaciones, "\n".join(violaciones)


def test_sin_print_en_el_backend() -> None:
    for archivo in BACKEND.rglob("*.py"):
        if "tests" in archivo.parts:
            continue
        for nodo in ast.walk(ast.parse(archivo.read_text(encoding="utf-8"))):
            if isinstance(nodo, ast.Call) and isinstance(nodo.func, ast.Name) and nodo.func.id == "print":
                pytest.fail(f"print() en {archivo.relative_to(BACKEND)}:{nodo.lineno}: usar logging")
