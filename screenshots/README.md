# Capturas

## Frontend (ya tomadas)

`frontend/` contiene capturas automáticas con Playwright, en 1600×1090 y en los dos temas:

```powershell
cd frontend; npx playwright install chromium; npm run screenshots
```

El script busca en la API una conversación de cada tipo (elegibilidad, aprobación pendiente, normativa y run
fallido) y no crea runs nuevos. Se ven en la sección "Interfaz" del README.

## Ejecución en vivo con su `trace_id` (ya tomadas)

`vivo/` sigue una consulta real de punta a punta con el mismo `trace_id`: en curso en la interfaz, terminada,
en la API (`GET /api/v1/runs/{run_id}`) y en Phoenix.

```powershell
cd frontend; npm run screenshots:vivo
```

**Crea un run real** (unos centavos de dólar). Con `RUN_ID=<id>` se engancha a un run ya encolado en lugar de
crear otro. Necesita el worker levantado.

## Phoenix (a tomar a mano)

Abrí http://localhost:6006 → proyecto **`licitaciones-intelligence`**. Para encontrar las trazas de una corrida
del smoke test, usá el rango horario y los `trace_id` que imprime el script (también están en
`docs/smoke_results.md`). Guardá cada captura con el nombre indicado.

| # | Archivo | Qué mostrar | Dónde encontrarlo |
|---|---|---|---|
| 1 | `phoenix-lista-trazas.png` | La lista de trazas de una corrida del smoke test, con estado, latencia y tokens. | Proyecto → pestaña **Traces**, filtrado por el rango horario de la corrida. |
| 2 | `phoenix-arbol-traza.png` | El árbol completo de un run de elegibilidad: `run.execute` → nodos del grafo (supervisor, requirements, eligibility…) → herramientas → retriever → llamadas al LLM. | Pestaña **Traces** ordenada por latencia: abrí una `run.execute` de más de un minuto (por ejemplo, la de 1 min 44 s de la prueba de carga) y expandí el árbol. Ojo: el `trace_id` que guarda el run es el de su **último tramo** (después de aprobar, unos milisegundos); el análisis completo está en el tramo anterior del mismo `run_id`. |
| 3 | `phoenix-hitl.png` | La pausa y la reanudación: el evento `hitl.pause` en el span de la primera ejecución y la segunda ejecución del mismo `run_id` después de aprobar. | Traza del caso 4. En el panel del span raíz, pestaña **Events**; filtrá por el atributo `run_id` para ver los dos tramos. |
| 4 | `phoenix-costo.png` | El costo por ejecución: tokens y costo de un run. | En la traza, el atributo `run.cost_usd` del span raíz y los tokens de cada span LLM (columnas de tokens/costo en la lista). |
| 5 | `phoenix-latencia-p95.png` | La latencia p95 del proyecto durante la prueba de carga. | Proyecto → métricas de latencia (P50/P99 en el encabezado del proyecto) en el rango de la prueba de carga; o la lista de trazas ordenada por latencia. |
| 6 | `phoenix-run-failed.png` | Un run FAILED con su traza en ERROR y la excepción. | Traza del caso 6 del smoke test: el span raíz en rojo, pestaña **Events** con la excepción `VectorStoreError`. |
| 7 | `phoenix-session.png` (opcional) | Una conversación de varios turnos agrupada como sesión. | Pestaña **Sessions**: cada `session.id` es un `thread_id`. |

**Atajo:** el enlace "Ver traza en Phoenix" del pie de cada respuesta en el frontend abre la traza directamente
(`/redirects/traces/<trace_id>`).
