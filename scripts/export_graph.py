"""Exporta el diagrama del grafo de agentes a docs/diagrams/graph.mmd (Mermaid).

No necesita API keys ni servicios: compila el grafo con dependencias vacías.

    python scripts/export_graph.py
"""

from __future__ import annotations

import sys
from pathlib import Path

RAIZ = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RAIZ))

from backend.agents.graph import export_mermaid  # noqa: E402
from backend.core.config import get_settings  # noqa: E402

DESTINO = RAIZ / "docs" / "diagrams" / "graph.mmd"


def main() -> None:
    diagrama = export_mermaid(DESTINO, get_settings())
    sys.stdout.write(f"Diagrama guardado en {DESTINO.relative_to(RAIZ)} ({len(diagrama.splitlines())} líneas)\n")


if __name__ == "__main__":
    main()
