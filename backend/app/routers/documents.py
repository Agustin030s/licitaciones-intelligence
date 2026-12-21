"""Documentos indexados y visor de páginas (lo usa el panel de citas del frontend)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Path, Query
from fastapi.responses import FileResponse

from backend.app.deps import ServiceDep, SettingsDep
from backend.app.schemas.common import problem_responses
from backend.app.schemas.documents import DocumentList, DocumentOut, PageOut
from backend.app.serializers import titulo_corto
from backend.core.errors import NotFoundError
from backend.domain.licitacion import DOC_ID_PATTERN

router = APIRouter(prefix="/documents", tags=["documents"])

DocId = Annotated[str, Path(pattern=DOC_ID_PATTERN, examples=["pliego-anses-2026-001"])]


@router.get("", summary="Pliegos y normativa indexados")
async def list_documents(service: ServiceDep) -> DocumentList:
    docs = await service.list_documents()
    items = []
    for d in docs:
        meta = service.pliego_meta(d.doc_id)
        items.append(
            DocumentOut(
                doc_id=d.doc_id,
                doc_type=d.doc_type,
                title=d.title,
                source_file=d.source_file,
                pages=d.pages,
                chunks=d.chunks,
                organismo=d.organismo,
                numero_proceso=d.numero_proceso,
                objeto=meta.objeto if meta else None,
                titulo_corto=titulo_corto(meta) if meta else None,
                fecha_apertura=meta.fecha_apertura if meta else None,
                documento_gde=meta.documento_gde if meta else None,
                has_pdf=await service.pdf_path_for(d) is not None,
            )
        )
    return DocumentList(items=items, total=len(items))


@router.get(
    "/{doc_id}/pages/{page}",
    summary="Texto de una página (visor de citas)",
    responses=problem_responses(404, 422),
)
async def get_page(
    doc_id: DocId,
    page: Annotated[int, Path(ge=1, le=10_000)],
    service: ServiceDep,
    settings: SettingsDep,
    highlight: Annotated[str | None, Query(max_length=500, description="Texto citado a resaltar.")] = None,
) -> PageOut:
    """El texto limpio de la página, el mismo que leyeron los agentes. Si está el PDF
    original, `pdf_url` lo abre en esa página."""
    info = await service.get_document(doc_id)
    texto = await service.get_page(doc_id, page)
    pdf = await service.pdf_path_for(info)
    meta = service.pliego_meta(doc_id)
    return PageOut(
        doc_id=doc_id,
        page=page,
        text=texto,
        highlight=highlight if highlight and highlight.lower() in texto.lower() else None,
        pdf_url=f"{settings.api_prefix}/documents/{doc_id}/pdf#page={page}" if pdf else None,
        documento_gde=meta.documento_gde if meta else None,
        total_pages=info.pages,
    )


@router.get(
    "/{doc_id}/pdf",
    response_class=FileResponse,
    summary="PDF original",
    responses={**problem_responses(404), 200: {"content": {"application/pdf": {}}}},
)
async def get_pdf(doc_id: DocId, service: ServiceDep) -> FileResponse:
    info = await service.get_document(doc_id)
    ruta = await service.pdf_path_for(info)
    if ruta is None:
        raise NotFoundError(f"El PDF de {doc_id} no está disponible en data/raw/.")
    # FileResponse lee el archivo en un threadpool: no bloquea el event loop.
    return FileResponse(
        ruta, media_type="application/pdf", filename=info.source_file, content_disposition_type="inline"
    )
