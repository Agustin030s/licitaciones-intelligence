"""Verifica contra la API real que cada esquema de salida estructurada COMPILA (cuesta < USD 0,01).

Uso:
    python scripts/check_llm_schemas.py

Por qué existe: la API de Anthropic compila cada JSON Schema en una gramática y rechaza con
"400 Schema is too complex" los que superan un límite interno que no se puede calcular de
antemano. Los tests unitarios controlan el presupuesto documentado (opcionales y uniones); este
script lo confirma con un pedido mínimo por esquema, con el mismo modelo y el mismo método
(`json_schema`) que usa cada agente. Correlo después de cambiar cualquier esquema.
"""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from langchain_core.messages import HumanMessage, SystemMessage

from backend.agents.requirements_agent import ESQUEMAS_LLM
from backend.agents.research_agent import SalidaInvestigacion
from backend.agents.supervisor import SupervisorDecision
from backend.agents.validation import JuicioLLM
from backend.core.config import get_settings
from backend.core.llm import LLMBundle, structured

PEDIDO = [
    SystemMessage(content="Es una prueba de formato. Completá el esquema con valores mínimos: null o listas vacías."),
    HumanMessage(content="No hay documentos: devolvé el objeto vacío más corto posible."),
]


async def main() -> int:
    settings = get_settings()
    llms = LLMBundle.from_settings(settings)
    casos: list[tuple[type[Any], Any, str]] = [
        *((s, llms.requirements, settings.specialist_model) for s in ESQUEMAS_LLM),
        (SalidaInvestigacion, llms.researcher, settings.specialist_model),
        (JuicioLLM, llms.judge, settings.judge_model),
        (SupervisorDecision, llms.supervisor, settings.supervisor_model),
    ]
    fallas = 0
    for schema, llm, modelo in casos:
        t0 = time.perf_counter()
        try:
            await structured(llm, schema, settings).ainvoke(PEDIDO)
            print(f"  OK     {schema.__name__:<22} {modelo:<20} {time.perf_counter() - t0:5.1f} s")
        except Exception as exc:  # se informa y se sigue con el resto
            fallas += 1
            print(f"  FALLA  {schema.__name__:<22} {modelo:<20} {type(exc).__name__}: {str(exc)[:160]}")
    print(f"\n{len(casos) - fallas}/{len(casos)} esquemas compilan y responden.")
    return 1 if fallas else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
