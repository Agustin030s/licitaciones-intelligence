"""Esquemas de salida estructurada: presupuesto de complejidad y extracción en dos pedidos.

Límites documentados de la salida estructurada de Anthropic (por request): 24 parámetros
opcionales y 16 con uniones; además hay un límite interno de tamaño de la gramática que se
alcanza antes con objetos anidados y campos opcionales ("400 Schema is too complex", visto en
el smoke test con RequisitosLicitacion: 22 opcionales y 15 uniones). Política del proyecto:
esquemas para el LLM sin campos opcionales y con a lo sumo 10 uniones.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import anthropic
import httpx
import pytest
from langchain_anthropic.chat_models import AnthropicInvalidRequestError
from pydantic import BaseModel

from backend.agents.base import extraer
from backend.agents.requirements_agent import (
    ESQUEMAS_LLM,
    DatosPliego,
    ExperienciaPliego,
    componer_requisitos,
    extraer_requisitos,
)
from backend.agents.research_agent import SalidaInvestigacion
from backend.agents.supervisor import SupervisorDecision
from backend.agents.validation import JuicioLLM
from backend.core.config import Settings
from backend.tests.agent_fakes import LID, FakeLLM, extraccion, requisitos

MAX_UNIONES = 10


def complejidad(modelo: type[BaseModel]) -> tuple[int, int]:
    """(opcionales, uniones) del JSON Schema, contando también los $defs."""
    esquema = modelo.model_json_schema()
    opcionales = uniones = 0
    for objeto in [esquema, *esquema.get("$defs", {}).values()]:
        requeridos = set(objeto.get("required", []))
        for nombre, prop in objeto.get("properties", {}).items():
            opcionales += nombre not in requeridos
            uniones += "anyOf" in prop or isinstance(prop.get("type"), list)
    return opcionales, uniones


@pytest.mark.parametrize("modelo", [*ESQUEMAS_LLM, SalidaInvestigacion, JuicioLLM])
def test_esquemas_del_llm_dentro_del_presupuesto(modelo: type[BaseModel]) -> None:
    opcionales, uniones = complejidad(modelo)
    assert opcionales == 0, f"{modelo.__name__}: {opcionales} campos opcionales"
    assert uniones <= MAX_UNIONES, f"{modelo.__name__}: {uniones} uniones"


def test_supervisor_casi_sin_opcionales() -> None:
    assert complejidad(SupervisorDecision)[0] <= 1


def test_componer_une_los_dos_pedidos() -> None:
    datos, experiencia = extraccion(DatosPliego), extraccion(ExperienciaPliego)
    assert componer_requisitos(LID, datos, experiencia, None) == requisitos()


def test_sin_experiencia_se_explica_el_faltante() -> None:
    req = componer_requisitos(LID, extraccion(DatosPliego), None, "TimeoutError")
    assert req.experiencia_exigida == []
    assert req.campos_faltantes[-1].campo == "experiencia_exigida" and "TimeoutError" in req.campos_faltantes[-1].motivo


def test_citas_con_formato_invalido_se_descartan() -> None:
    datos = extraccion(
        DatosPliego, citas=[{"doc_id": "NO VALIDO", "page": 3, "texto": "x"}, {"doc_id": LID, "page": 0, "texto": "y"}]
    )
    assert componer_requisitos(LID, datos, None, "x").citas == []


async def test_falla_la_experiencia_pero_quedan_los_datos(settings: Settings) -> None:
    def responder(schema: Any, entrada: Any) -> Any:
        if schema is ExperienciaPliego:
            raise ValueError("salida truncada")
        return extraccion(schema)

    req, error = await extraer_requisitos(FakeLLM(estructurado=responder), LID, "cuerpo", settings)
    assert error is None and req is not None and req.garantia_oferta_pct == 5
    assert "salida truncada" in req.campos_faltantes[-1].motivo


async def test_sin_datos_generales_no_hay_requisitos(settings: Settings) -> None:
    def responder(schema: Any, entrada: Any) -> Any:
        if schema is DatosPliego:
            raise ValueError("salida truncada")
        return extraccion(schema)

    req, error = await extraer_requisitos(FakeLLM(estructurado=responder), LID, "cuerpo", settings)
    assert req is None and error and "salida truncada" in error


async def test_un_400_no_se_reintenta(settings: Settings) -> None:
    llamadas: list[Any] = []
    respuesta = httpx.Response(400, request=httpx.Request("POST", "https://api.anthropic.com/v1/messages"))

    def responder(schema: Any, entrada: Any) -> Any:
        llamadas.append(schema)
        raise AnthropicInvalidRequestError("Schema is too complex", response=respuesta, body=None)

    resultado, error = await extraer(FakeLLM(estructurado=responder), DatosPliego, [], settings)
    assert resultado is None and error and "Schema is too complex" in error and len(llamadas) == 1
    assert issubclass(AnthropicInvalidRequestError, anthropic.BadRequestError)


async def test_otros_errores_se_reintentan_una_vez(settings: Settings) -> None:
    llamadas: list[Any] = []

    def responder(schema: Any, entrada: Any) -> Any:
        llamadas.append(schema)
        raise ValueError("JSON mal formado")

    await extraer(FakeLLM(estructurado=responder), DatosPliego, [], settings)
    assert len(llamadas) == 2


def test_fixture_callable(make_settings: Callable[..., Settings]) -> None:
    assert make_settings().specialist_model
