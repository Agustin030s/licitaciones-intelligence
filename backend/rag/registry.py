"""Registro de documentos indexados y texto limpio de cada página.

El vector store guarda chunks, pero el visor de citas y la herramienta
`leer_pagina(doc_id, page)` necesitan la PÁGINA completa y exacta, sin el
solapamiento entre chunks. El registro guarda:

- `manifest.json`: un `DocumentInfo` por documento (lo sirve GET /documents);
- `pages/<doc_id>.json`: {página: texto limpio}.

Son archivos JSON (E/S en `asyncio.to_thread`) junto al vector store. Los escribe
solo la ingesta; la API y el worker solo los leen.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
from pathlib import Path

from backend.core.errors import NotFoundError
from backend.rag.models import DocumentInfo


def _escribir_atomico(path: Path, contenido: str) -> None:
    """Escribe a un temporal y lo renombra: un lector nunca ve un JSON a medio escribir."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(contenido)
    os.replace(tmp, path)


class DocumentRegistry:
    def __init__(self, directorio: Path) -> None:
        self.dir = directorio
        self._manifest = directorio / "manifest.json"
        self._pages_dir = directorio / "pages"

    def _leer_manifest(self) -> dict[str, DocumentInfo]:
        if not self._manifest.exists():
            return {}
        datos = json.loads(self._manifest.read_text(encoding="utf-8"))
        return {d["doc_id"]: DocumentInfo.model_validate(d) for d in datos}

    async def list_documents(self) -> list[DocumentInfo]:
        docs = await asyncio.to_thread(self._leer_manifest)
        return sorted(docs.values(), key=lambda d: (d.doc_type, d.doc_id))

    async def get_document(self, doc_id: str) -> DocumentInfo:
        docs = await asyncio.to_thread(self._leer_manifest)
        if doc_id not in docs:
            raise NotFoundError(f"El documento '{doc_id}' no está indexado.")
        return docs[doc_id]

    async def save_document(self, info: DocumentInfo, paginas: dict[int, str]) -> None:
        def guardar() -> None:
            _escribir_atomico(
                self._pages_dir / f"{info.doc_id}.json",
                json.dumps({str(k): v for k, v in sorted(paginas.items())}, ensure_ascii=False),
            )
            docs = self._leer_manifest()
            docs[info.doc_id] = info
            _escribir_atomico(
                self._manifest, json.dumps([d.model_dump() for d in docs.values()], ensure_ascii=False, indent=1)
            )

        await asyncio.to_thread(guardar)

    async def remove_document(self, doc_id: str) -> None:
        def borrar() -> None:
            docs = self._leer_manifest()
            docs.pop(doc_id, None)
            _escribir_atomico(self._manifest, json.dumps([d.model_dump() for d in docs.values()], ensure_ascii=False))
            (self._pages_dir / f"{doc_id}.json").unlink(missing_ok=True)

        await asyncio.to_thread(borrar)

    async def get_page(self, doc_id: str, page: int) -> str:
        def leer() -> dict[str, str]:
            path = self._pages_dir / f"{doc_id}.json"
            if not path.exists():
                raise NotFoundError(f"El documento '{doc_id}' no está indexado.")
            datos: dict[str, str] = json.loads(path.read_text(encoding="utf-8"))
            return datos

        paginas = await asyncio.to_thread(leer)
        if str(page) not in paginas:
            raise NotFoundError(f"El documento '{doc_id}' no tiene texto en la página {page}.")
        return paginas[str(page)]

    async def clear(self) -> None:
        def limpiar() -> None:
            self._manifest.unlink(missing_ok=True)
            if self._pages_dir.exists():
                for archivo in self._pages_dir.glob("*.json"):
                    archivo.unlink()

        await asyncio.to_thread(limpiar)
