# ADR 0003 — Streaming: SSE alimentado por Redis Streams

- **Estado:** Aceptada (Fase 0)
- **Criterios de la rúbrica:** Arquitectura y coherencia, Robustez técnica

## Contexto

El grafo corre en un **worker**, no en el proceso que atiende al cliente. El frontend tiene que ver en vivo qué agente trabaja, qué herramienta usa, los tokens de la respuesta y las solicitudes de aprobación. Además, tiene que poder **reconectarse sin perder eventos**.

## Decisión

- El worker traduce cada evento de `graph.astream(stream_mode=["updates", "messages", "custom"])` a un `RunEvent` Pydantic tipado (una unión discriminada por `type`) y lo publica con `XADD run:{run_id}:events` (con `MAXLEN` aproximado y TTL).
- La API expone `GET /api/v1/runs/{id}/stream` como **Server-Sent Events**. Lee con `XREAD BLOCK` y usa el ID de cada entrada del stream como `id:` del evento SSE. Con el header `Last-Event-ID`, el cliente retoma exactamente desde donde se cortó.
- `XREAD BLOCK` usa un timeout de **2 s**, menor que el `socket_timeout=5` por defecto de redis-py, y se reintenta en un bucle. Si el bloqueo supera el `socket_timeout`, redis-py lanza *"Timeout reading from ..."*. Lo aprendí en la práctica.
- Se envía un heartbeat (comentario SSE) cada 15 s para que los proxies no corten la conexión. El stream se cierra solo tras `run.completed` o `run.failed`.

## Alternativas descartadas

- **WebSocket:** es bidireccional y no lo necesitamos (las aprobaciones son un POST aparte). Además, no tiene reconexión con `Last-Event-ID` incorporada y complica nginx y los proxies.
- **Redis Pub/Sub:** si el cliente no está conectado en ese momento, el mensaje se pierde. No permite reconectar ni que un cliente que llega tarde reproduzca el historial.
- **Polling de `GET /runs/{id}`:** se mantiene como alternativa, pero no sirve para tokens en vivo.

## Consecuencias

- Los eventos de un run son reproducibles mientras viva su TTL. Sirven para depurar y para el smoke test.
- Un cliente puede abrir el stream antes o después de que el worker empiece: siempre ve todo desde el principio (o desde `Last-Event-ID`).
