# Arquitectura

Este documento describe las capas del backend, el recorrido de una pregunta de punta a punta y las reglas de
dependencia entre capas. Las decisiones que lo justifican están en los [ADRs](adr/README.md).

## Capas

```mermaid
flowchart BT
    domain["domain<br/>modelos compartidos (Pydantic)"]
    core["core<br/>config · errores · LLM · observabilidad"]
    rag["rag<br/>loaders · chunking · ingesta · recuperación"]
    tools["tools<br/>búsqueda · cálculos · CRM"]
    agents["agents<br/>estado · nodos · grafo LangGraph"]
    services["services<br/>runtime · JobStore · EventBus · run_executor"]
    app["app<br/>FastAPI /api/v1"]
    worker["worker<br/>proceso que ejecuta runs"]

    core --> domain
    rag --> core
    tools --> rag
    agents --> tools
    services --> agents
    app --> services
    worker --> services
```

Cada flecha va de la capa que importa a la que es importada. Las de abajo no conocen a las de arriba.

| Capa | Qué contiene | Qué NO puede importar |
|---|---|---|
| `domain` | Modelos que cruzan capas: requisitos, citas, informe de elegibilidad, datos del portal, runs y eventos. Sin I/O. | Ninguna otra capa del proyecto. |
| `core` | `Settings` (pydantic-settings, secretos como `SecretStr`), jerarquía de errores con código estable, fábrica de LLMs (Anthropic; OpenAI opcional y perezoso), costos, logging JSON y observabilidad (Phoenix/OpenInference). | `app`, `agents`, `rag`, `tools`, `services`, `worker`. |
| `rag` | Loader de PDF por página (pypdf), limpieza y chunking por tokens, embeddings de Voyage, vector store (Chroma o Pinecone detrás de una interfaz), BM25, fusión RRF, reranker y el registro de páginas que usa el visor. | `agents`, `app`, `services`, `worker`, FastAPI. |
| `tools` | Herramientas con argumentos Pydantic: búsqueda en pliegos y normativa, lectura de página, cálculos deterministas (garantías, plazos, experiencia) y el CRM simulado. | LangGraph, `agents`, `app`, `worker`. |
| `agents` | Estado del grafo, supervisor, especialistas, validación (reglas + juez), HITL y `build_graph(checkpointer, deps)` con inyección de dependencias. | FastAPI, Starlette, `app`, `worker`, `services`. |
| `services` | Casos de uso: `RunService` (crear, aprobar, cancelar), `JobStore` (runs y threads en Redis, transiciones atómicas, cola y leases), `EventBus` (Redis Streams), `run_executor` (ejecuta un tramo del grafo) y `Runtime` (arma y cierra todo). | FastAPI, Starlette, `app`, `worker`. |
| `app` | Routers, esquemas HTTP, problem+json, `X-Request-ID`, CORS, rate limit, idempotencia, SSE. | LangGraph, `agents`, `worker`. |
| `worker` | El proceso que consume la cola y llama a `run_executor`; apagado ordenado. | FastAPI, Starlette, `app`. |

Estas reglas no son una convención: `backend/tests/unit/test_architecture.py` recorre los imports de cada módulo
y falla si una capa importa algo prohibido.

**Por qué así:**
- La API no conoce LangGraph: se puede cambiar el motor de agentes sin tocar los endpoints, y la API no puede
  ejecutar el grafo dentro de una request por accidente.
- Los agentes no conocen HTTP ni la persistencia de runs: se testean con LLMs simulados y un checkpointer en
  memoria, sin levantar servidores.
- El `run_executor` vive en `services` y lo usan tanto la API (con `WORKER_CONCURRENCY > 0`, útil en desarrollo)
  como el worker. Es un solo código para los dos modos.

## Una pregunta de punta a punta

```mermaid
sequenceDiagram
    autonumber
    actor U as Usuario
    participant F as Frontend
    participant A as API (FastAPI)
    participant R as Redis
    participant W as Worker
    participant G as Grafo (LangGraph)
    participant L as Anthropic / Voyage

    U->>F: "¿Nos conviene presentarnos?" + licitación + fecha
    F->>A: POST /threads/{id}/runs (Idempotency-Key)
    A->>R: hash run:* PENDING + LPUSH cola (una transacción)
    A-->>F: 202 {run_id}
    F->>A: GET /runs/{id}/stream (SSE)
    A->>R: XREAD BLOCK 2 s (en bucle)
    W->>R: BRPOP cola (2 s) + lease
    W->>R: RUNNING
    W->>G: astream(entrada, checkpoint del thread)
    G->>G: prepare_run: costo estimado > umbral
    G-->>W: interrupt (presupuesto)
    W->>R: AWAITING_APPROVAL + XADD hitl.required
    R-->>A: evento
    A-->>F: event: hitl.required
    U->>F: Aprobar (key en el header, no se guarda)
    F->>A: POST /runs/{id}/approval
    A->>R: PENDING + resume_decision + LPUSH cola
    W->>G: Command(resume=decisión) desde el checkpoint
    loop supervisor → especialistas
        G->>L: LLM (Sonnet/Haiku) y herramientas (búsqueda, cálculos)
        G-->>W: agent.started / tool.called / tool.result / token
        W->>R: XADD eventos
        R-->>A: eventos
        A-->>F: SSE en vivo
    end
    G-->>W: respuesta validada (o interrupt para registrar la oportunidad)
    W->>R: DONE + resultado + uso y costo + run.completed
    A-->>F: event: run.completed
    F->>A: GET /runs/{id} (informe, citas, trace_id)
```

1. **Entrada:** el router valida el cuerpo con Pydantic (`RunCreate`), aplica el rate limit por IP y la
   idempotencia, y le asigna un `X-Request-ID` que viaja a los logs y a la traza.
2. **Encolado:** el `JobStore` crea el run y lo encola en la **misma transacción** de Redis, así nunca queda un
   run creado pero sin encolar. Si la conversación ya tiene un run activo, responde `409`.
3. **Ejecución:** el worker toma el run con un lease (`SET NX EX`) y ejecuta el grafo con el `thread_id` como
   clave del checkpoint. Antes de cada paso revisa si lo cancelaron.
4. **Eventos:** los nodos publican eventos de dominio (`agent.started`, `tool.called`, `token`, `citation`…); el
   worker les agrega el `run_id` y los escribe en un Redis Stream por run. La API los transmite por SSE. Cada
   evento lleva su id, y con `Last-Event-ID` el cliente retoma sin perder ni repetir nada.
5. **Pausas (HITL):** `interrupt()` corta el grafo y deja el estado en el checkpoint. El run pasa a
   `AWAITING_APPROVAL` y no ocupa ningún worker mientras espera. La decisión lo reencola y cualquier worker lo
   retoma desde ese punto.
6. **Cierre:** el resultado (requisitos, informe, cálculos, fuentes, validación) y el uso de tokens con su costo
   se guardan en el hash del run. Cualquier excepción, timeout o servicio caído termina en `FAILED` con un error
   en lenguaje claro y la traza en ERROR.

## Lecturas bloqueantes de Redis

redis-py usa `socket_timeout=5` por defecto. Una lectura bloqueante más larga (`BRPOP` o `XREAD BLOCK`) cortaría
con "Timeout reading from…". Por eso todas bloquean `REDIS_BLOCK_TIMEOUT_S = 2` segundos y se repiten en un
bucle, que además permite ver a tiempo la orden de apagado. Todos los clientes son `redis.asyncio`: nada síncrono
dentro de un `async def`.

## Observabilidad

- **Phoenix** recibe las trazas por OTLP (`phoenix.otel.register` + los instrumentors de OpenInference para
  LangChain y LangGraph). El árbol de una traza muestra agente → herramienta → retriever → LLM, con la latencia de
  cada tramo.
- **Atributos por traza:** `session.id` (el `thread_id`), `run_id`, `request_id`, si hubo HITL y el estado final.
  Las pausas y reanudaciones quedan como eventos del span.
- **Spans propios** para el worker, el job store, el event bus y la ingesta.
- Si Phoenix no está disponible, el sistema funciona igual: la observabilidad nunca tumba el servicio.
- Los logs son JSON, con `run_id` y `request_id` en cada línea.
