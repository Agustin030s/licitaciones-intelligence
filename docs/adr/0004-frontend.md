# ADR 0004 — Frontend: React + Vite + TypeScript como capa delgada

- **Estado:** Aceptada (Fase 0; implementada en la Fase 6)
- **Criterios de la rúbrica:** Arquitectura y coherencia, Documentación y despliegue

## Contexto

El producto necesita una interfaz que muestre lo que la API ya hace: chat en streaming, la línea de tiempo de los agentes, las citas navegables y la aprobación HITL. La rúbrica premia las capas claras, no la lógica en el cliente.

## Decisión

- **React + Vite + TypeScript + Tailwind**, como SPA estática que se construye en una imagen de Node y se sirve con **nginx** en el docker-compose.
- **Sin lógica de negocio:** el frontend solo consume `/api/v1`. Los tipos de TypeScript reflejan los esquemas Pydantic (`RunEvent`, `RunOut`, `InformeElegibilidad`).
- El SSE se consume con `fetch` y un stream legible, en lugar de `EventSource`. Así se puede enviar `Last-Event-ID` al reconectar manualmente y controlar los reintentos.
- La URL de la API viene de `VITE_API_BASE_URL` (por defecto `/api/v1`, relativa: nginx en Docker y el proxy de Vite en desarrollo la reenvían al servicio `api`, así que el navegador ve un solo origen). **No hay ninguna key en el bundle.** La key de aprobación se escribe en un campo, se manda en un header y no se guarda (ni en `localStorage` ni en el estado global).

## Alternativas descartadas

- **Next.js:** el SSR no aporta nada a una herramienta interna y suma un runtime de Node en producción.
- **Streamlit / Gradio:** rápidos, pero mezclan UI y backend en Python y no demuestran una API desacoplada.

## Consecuencias

- Hay dos builds (Python y Node). El `docker compose up --build` los resuelve los dos.
- CORS configurable en la API (`CORS_ORIGINS`) para el modo de desarrollo con `npm run dev`.
