"""Métricas de recuperación: funciones puras, sin APIs ni dependencias externas.

Reutilizadas de la pre-entrega 4 (rag-fastapi-pinecone/src/metrics.py), con un cambio:
allá la unidad era el DOCUMENTO; acá es la PÁGINA ("doc_id p.N"), porque las citas del
sistema apuntan a páginas y un pliego de 90 páginas "acertado" no sirve si la página
es otra. Comparar por página (y no por chunk) mantiene válido el golden set aunque
cambie el chunking: los IDs de chunk cambian, la página que responde no.
"""

from __future__ import annotations


def _validar_k(k: int) -> None:
    if k <= 0:
        raise ValueError(f"k debe ser mayor que 0 (recibido: {k}).")


def page_key(doc_id: str, page: int) -> str:
    """Unidad de comparación: 'compendio-onc-2023 p.86'."""
    return f"{doc_id} p.{page}"


def hit_at_k(recuperadas: list[str], relevantes: list[str], k: int) -> float:
    """1.0 si al menos una página relevante está en el top-k (hit rate / Success@k)."""
    _validar_k(k)
    objetivo = set(relevantes)
    return 1.0 if any(p in objetivo for p in recuperadas[:k]) else 0.0


def recall_at_k(recuperadas: list[str], relevantes: list[str], k: int) -> float:
    """Recall@k clásico: páginas relevantes recuperadas / total de páginas relevantes.

    Usa conjuntos: dos chunks de la misma página cuentan como UNA página recuperada.
    Con una sola página relevante coincide con `hit_at_k`.
    """
    _validar_k(k)
    objetivo = set(relevantes)
    if not objetivo:
        return 0.0
    return len(set(recuperadas[:k]) & objetivo) / len(objetivo)


def precision_at_k(recuperadas: list[str], relevantes: list[str], k: int) -> float:
    """Precision@k: chunks del top-k que vienen de una página relevante, dividido k.

    Cuenta chunks (no páginas únicas): si 3 de los 5 chunks son de la página correcta,
    el LLM recibió 3 fragmentos útiles. Siempre se divide por k: los huecos cuentan
    como no relevantes. Con una sola página relevante el techo práctico es bajo (una
    página da 1 a 3 chunks), por eso se lee junto con el recall y el MRR.
    """
    _validar_k(k)
    objetivo = set(relevantes)
    return sum(1 for p in recuperadas[:k] if p in objetivo) / k


def reciprocal_rank(recuperadas: list[str], relevantes: list[str], k: int) -> float:
    """1 / posición del primer resultado relevante (0.0 si no hay). Promediado da el MRR."""
    _validar_k(k)
    objetivo = set(relevantes)
    for posicion, pagina in enumerate(recuperadas[:k], start=1):
        if pagina in objetivo:
            return 1.0 / posicion
    return 0.0
