"""Herramientas de búsqueda (sobre un corpus en memoria) y outbox del CRM (fakeredis)."""

from __future__ import annotations

from typing import Any

import fakeredis
import pytest
from langchain_core.messages import ToolMessage

from backend.domain.licitacion import Recomendacion
from backend.tests.agent_fakes import LID, NORMA_DOC, FakeBuscador, FakePaginas, cargar_corpus
from backend.tools.crm_tools import CrmOutbox, RegistrarOportunidadArgs, ResultadoRegistro
from backend.tools.search_tools import PaginaLeida, ResultadoBusqueda, SearchToolkit


@pytest.fixture
def kit() -> SearchToolkit:
    corpus = cargar_corpus()
    return SearchToolkit(buscador=FakeBuscador(corpus), paginas=FakePaginas(corpus))


async def _invocar(tool: Any, args: dict[str, Any]) -> Any:
    mensaje = await tool.ainvoke({"type": "tool_call", "id": "c1", "name": tool.name, "args": args})
    assert isinstance(mensaje, ToolMessage)
    return mensaje.artifact


def _tools(kit: SearchToolkit, **kwargs: Any) -> dict[str, Any]:
    return {t.name: t for t in kit.tools(**kwargs)}


async def test_buscar_en_pliegos_filtra_por_tipo_y_licitacion(kit: SearchToolkit) -> None:
    salida = await _invocar(_tools(kit)["buscar_en_pliegos"], {"consulta": "garantía de oferta", "licitacion_id": LID})
    assert isinstance(salida, ResultadoBusqueda) and salida.ok
    assert salida.filtro == {"doc_type": "pliego", "doc_id": LID}
    assert salida.fragmentos and all(f.doc_id == LID for f in salida.fragmentos)
    assert salida.fragmentos[0].etiqueta == f"[{LID} p.{salida.fragmentos[0].page}]"


async def test_licitacion_fija_no_se_puede_cambiar_desde_el_llm(kit: SearchToolkit) -> None:
    tools = {t.name: t for t in kit.tools_de_requisitos(LID)}
    assert set(tools) == {"buscar_en_pliegos", "leer_pagina"}
    salida = await _invocar(tools["buscar_en_pliegos"], {"consulta": "garantía", "licitacion_id": "pliego-otro"})
    assert salida.filtro["doc_id"] == LID


async def test_normativa_resuelve_el_nombre_de_la_norma(kit: SearchToolkit) -> None:
    buscar = _tools(kit)["buscar_en_normativa"]
    exacta = await _invocar(buscar, {"consulta": "garantía de oferta", "norma": "decreto 1030/2016"})
    assert exacta.filtro == {"doc_type": "normativa", "norma": "Decreto 1030/2016"} and exacta.nota is None
    parcial = await _invocar(buscar, {"consulta": "garantía de oferta", "norma": "1030/2016"})
    assert parcial.filtro["norma"] == "Decreto 1030/2016"
    desconocida = await _invocar(buscar, {"consulta": "garantía de oferta", "norma": "Ley 80"})
    assert "norma" not in desconocida.filtro and "Ley 80" in (desconocida.nota or "")
    assert all(f.doc_id == NORMA_DOC for f in desconocida.fragmentos)


async def test_referencia_exacta_usa_bm25(kit: SearchToolkit) -> None:
    salida = await _invocar(
        _tools(kit)["buscar_referencia_exacta"], {"consulta": "artículo 78", "doc_type": "normativa"}
    )
    assert salida.modo == "bm25"
    assert kit.buscador.llamadas[-1]["mode"] == "bm25"  # type: ignore[attr-defined]


async def test_sin_resultados_sugiere_reformular(kit: SearchToolkit) -> None:
    salida = await _invocar(_tools(kit)["buscar_en_pliegos"], {"consulta": "xyzzy inexistente"})
    assert salida.fragmentos == [] and "Sin resultados" in (salida.nota or "")


async def test_leer_pagina_y_pagina_inexistente(kit: SearchToolkit) -> None:
    leer = _tools(kit)["leer_pagina"]
    pagina = await _invocar(leer, {"doc_id": LID, "page": 6})
    assert isinstance(pagina, PaginaLeida) and pagina.ok and "15/03/2027" in pagina.texto
    assert pagina.etiqueta == f"[{LID} p.6]" and not pagina.truncada
    error = await _invocar(leer, {"doc_id": LID, "page": 99})
    assert error.ok is False and "página 99" in (error.error or "")


async def test_error_del_buscador_no_corta_el_bucle(kit: SearchToolkit) -> None:
    class Roto:
        async def search(self, *args: Any, **kwargs: Any) -> list[Any]:
            raise ConnectionError("vector store caído")

    kit.buscador = Roto()
    for nombre in ("buscar_en_pliegos", "buscar_en_normativa", "buscar_referencia_exacta"):
        salida = await _invocar(_tools(kit)[nombre], {"consulta": "garantía"})
        assert salida.ok is False and salida.error, nombre


async def test_una_falla_de_infraestructura_corta_el_run(kit: SearchToolkit) -> None:
    from backend.core.errors import EmbeddingError, VectorStoreError

    for error in (VectorStoreError("Chroma caído"), EmbeddingError("Voyage caído")):

        class Caido:
            async def search(self, *args: Any, exc: Exception = error, **kwargs: Any) -> list[Any]:
                raise exc

        kit.buscador = Caido()
        with pytest.raises(type(error)):
            await _invocar(_tools(kit)["buscar_en_pliegos"], {"consulta": "garantía"})


# --- CRM ------------------------------------------------------------------------
@pytest.fixture
def outbox() -> CrmOutbox:
    return CrmOutbox(fakeredis.FakeAsyncRedis(decode_responses=True), "crm:test")


def _args(**cambios: Any) -> RegistrarOportunidadArgs:
    base: dict[str, Any] = {
        "licitacion_id": LID,
        "recomendacion": Recomendacion.PRESENTARSE,
        "responsable": "ana.perez",
        "puntaje": 90,
    }
    return RegistrarOportunidadArgs(**(base | cambios))


async def test_registrar_oportunidad_escribe_en_el_outbox(outbox: CrmOutbox) -> None:
    opp = await outbox.registrar(_args())
    assert opp.oportunidad_id.startswith("opp_") and not opp.duplicada
    assert [o.oportunidad_id for o in await outbox.listar()] == [opp.oportunidad_id]


async def test_registro_idempotente(outbox: CrmOutbox) -> None:
    primera = await outbox.registrar(_args(clave_idempotencia="thr_1:pliego"))
    segunda = await outbox.registrar(_args(clave_idempotencia="thr_1:pliego"))
    assert segunda.duplicada and segunda.oportunidad_id == primera.oportunidad_id
    assert len(await outbox.listar()) == 1  # el reintento no duplica el alta en el CRM
    assert await outbox.redis.ttl("crm:test:idem:thr_1:pliego") > 0


async def test_herramienta_registrar_oportunidad(outbox: CrmOutbox) -> None:
    salida = await _invocar(
        outbox.tool(), {"licitacion_id": LID, "recomendacion": "PRESENTARSE_CON_RIESGOS", "responsable": "ana.perez"}
    )
    assert isinstance(salida, ResultadoRegistro) and salida.ok and salida.oportunidad is not None
    assert salida.oportunidad.recomendacion is Recomendacion.PRESENTARSE_CON_RIESGOS


async def test_herramienta_informa_si_redis_falla() -> None:
    class RedisCaido:
        async def lpush(self, *args: Any) -> None:
            raise ConnectionError("Redis caído")

    salida = await _invocar(
        CrmOutbox(RedisCaido(), "crm").tool(),
        {"licitacion_id": LID, "recomendacion": "PRESENTARSE", "responsable": "ana.perez"},
    )
    assert salida.ok is False and salida.oportunidad is None
