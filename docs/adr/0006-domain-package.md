# ADR 0006 — Paquete `backend/domain` para los modelos compartidos

- **Estado:** Aceptada (Fase 1)
- **Criterios de la rúbrica:** Arquitectura y coherencia, Robustez técnica

## Contexto

Las reglas de capas dicen que la API no conoce LangGraph, que los agentes no conocen FastAPI y que las herramientas no conocen el grafo. Pero hay modelos que **las tres capas** necesitan: el perfil de la empresa (lo usan las herramientas y la API), `RequisitosLicitacion` e `InformeElegibilidad` (los producen los agentes y los devuelve la API), y `RunStatus` / `RunEvent` (los escribe el worker y los lee la API para el SSE).

Si viven en `agents/state.py`, la API tendría que importar el módulo del grafo. Si viven en `app/schemas`, los agentes tendrían que importar la API.

## Decisión

Un paquete **`backend/domain/`** (shared kernel) que solo depende de Pydantic y la biblioteca estándar:

- `company.py`: `PerfilEmpresa` y sus partes;
- `licitacion.py`: `Cita`, `RequisitosLicitacion`, `EvaluacionRequisito`, `InformeElegibilidad` y `Calculo`;
- `runs.py`: `RunStatus` con su máquina de estados, los `RunEvent` tipados y `Usage`.

Todos importan de `domain`; `domain` no importa a nadie. Lo hace cumplir un test de dependencias (`test_architecture.py`).

## Consecuencias

- `app/schemas/` contiene solo lo propio de HTTP (requests, responses, problem+json) y reutiliza los modelos de dominio.
- El frontend refleja estos mismos modelos en TypeScript.
