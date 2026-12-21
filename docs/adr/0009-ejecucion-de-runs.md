# ADR 0009 — Ejecución de runs: cola, worker y manejo de fallos

- **Estado:** Aceptada (Fase 4)
- **Criterios de la rúbrica:** Robustez técnica, Persistencia y observabilidad, Arquitectura y coherencia

## Contexto

Un análisis completo tarda decenas de segundos y puede pausarse esperando una aprobación humana. La API tiene que responder enseguida, no puede perder trabajo si un proceso se reinicia y nunca puede dejar a un cliente esperando un run "fantasma".

## Decisión

1. **Productor/consumidor sobre Redis.** `POST /threads/{id}/runs` crea el run y lo encola (`LPUSH runs:queue`) en la **misma transacción** (MULTI/EXEC). Así nunca queda un run creado sin encolar. Responde 202. Los workers hacen `BRPOP` con un bloqueo de 2 s, menor que el `socket_timeout` de 5 s de redis-py.
2. **La ejecución vive en `services/run_executor.py`.** La usan los workers in-process (lifespan de la API, `WORKER_CONCURRENCY`) y el proceso separado (`python -m backend.worker.worker`). La API no importa LangGraph ni `backend.worker`; el test de arquitectura lo verifica.
3. **Un solo run activo por conversación.** Dos runs sobre el mismo `thread_id` escribirían el mismo checkpoint. El segundo `POST` recibe **409** hasta que el primero termine, se responda su aprobación o se cancele.
4. **El checkpoint decide desde dónde seguir** (`prepare_input`):
   - una pausa con la decisión de este run → `Command(resume=...)`;
   - un turno a medio hacer después de un reinicio → `None` (sigue desde el último checkpoint);
   - si no, un turno nuevo. Una entrada nueva sobre una pausa vieja (de un run cancelado) la descarta: lo verifiqué con LangGraph 1.3.
5. **Máquina de estados.** `RUNNING → REJECTED` es válida: el rechazo lo aplica el grafo al reanudar (`AWAITING_APPROVAL → PENDING → RUNNING`). Toda transición usa WATCH/MULTI/EXEC: de dos aprobaciones simultáneas, gana una.
6. **FAILED ante cualquier excepción**, con `asyncio.timeout(RUN_TIMEOUT_S)` como límite global:
   - excepciones del LLM, de Redis y del vector store;
   - `GraphRecursionError`.

   En todos los casos se guardan `error.type` y `error.message`, se publica `run.failed` y el span `run.execute` queda en ERROR.
7. **Una falla de infraestructura corta el run.** Las herramientas convierten en `ok=False` los errores del *pedido* (una página inexistente, argumentos inválidos). En cambio, vuelven a lanzar `VectorStoreError`, `EmbeddingError`, `StorageError` y `ConfigError`: con el vector store caído, el LLM respondería "no encontré información" sobre un corpus que nunca consultó, una respuesta sin fundamento que parece válida.
8. **Falla inyectable para el smoke test.** El header `X-Fault-Injection: vector_store` simula el vector store caído en ese run. Solo funciona con `ENABLE_FAULT_INJECTION=true` (apagado por defecto). Usa una ContextVar, así que no afecta a otros runs en paralelo.
9. **Recuperación y apagado:**
   - al arrancar, los runs RUNNING sin lease se reencolan, y también los PENDING que quedaron fuera de la cola;
   - al apagar, se deja de tomar trabajo y se espera `SHUTDOWN_GRACE_S`;
   - lo que se corta se retoma desde su checkpoint al volver a arrancar.
10. **Cancelación cooperativa.** `POST /cancel` pasa el run a CANCELLED y publica el cierre del stream. El worker consulta el estado entre nodos (un `HGET`) y corta en el próximo paso.

## Alternativas descartadas

- **Celery / RQ / arq:** suman un framework para algo que con una lista de Redis y leases (`SET NX EX`) se resuelve en ~100 líneas testeables con fakeredis.
- **Varios runs en paralelo por thread con un lock en el worker:** el segundo run quedaría esperando sin que el cliente sepa por qué. El 409 es explícito.
- **Informar al LLM las fallas de infraestructura (`ok=False`):** produce respuestas que parecen válidas pero no lo son. Es peor que un FAILED claro.

## Consecuencias

- El frontend tiene que deshabilitar el envío mientras hay un run activo, o mostrar el 409.
- `GET /threads/{id}` lee el historial del checkpoint. Cada turno cierra con un mensaje `assistant` (lo agrega `propose_action`, o el rechazo del presupuesto), y las notas internas de los agentes no aparecen en el chat.
