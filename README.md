# Analista de Licitaciones Públicas — The Intelligence System

[![CI](https://github.com/Agustin030s/licitaciones-intelligence/actions/workflows/ci.yml/badge.svg)](https://github.com/Agustin030s/licitaciones-intelligence/actions/workflows/ci.yml)

Proyecto final del curso de AI Engineering. Es un analista que lee licitaciones públicas **reales** de
Argentina (pliegos publicados en COMPR.AR) y la normativa de compras del Estado, y responde si a una empresa le
conviene presentarse: qué requisitos cumple, cuáles no, qué riesgos hay y de dónde sale cada dato.

**Para quién:** el área comercial de **Andes Tecnología S.A.**, una empresa de software **ficticia** (su perfil
está en `data/company/perfil_empresa.json`). Hoy alguien tiene que leer pliegos de 20 a 90 páginas, cruzar cada
requisito con los antecedentes de la empresa y con el Decreto 1030/2016, y decidir en pocos días. El sistema hace
esa primera lectura en un par de minutos y deja cada afirmación citada a su página, para que una persona la
verifique y apruebe.

**Qué combina:**
- **RAG** sobre 12 pliegos y el compendio normativo de la ONC, con citas `[doc_id p.N]` verificadas.
- **Agentes con un supervisor:** investigador, requisitos, elegibilidad, síntesis y validación. Los cálculos los
  hacen herramientas deterministas, nunca el LLM.
- **Aprobación humana (HITL)** antes de gastar más de un umbral y antes de registrar una oportunidad en el CRM.
- **API profesional** (FastAPI, `/api/v1`) con worker, cola en Redis, streaming SSE y reconexión sin pérdida.
- **Persistencia y trazabilidad:** el checkpointer sobrevive a reinicios y cada run queda trazado en Phoenix.

![Interfaz](screenshots/frontend/elegibilidad-claro.png)

## Índice

1. [Inicio rápido](#inicio-rápido)
2. [Arquitectura](#arquitectura)
3. [Grafo de agentes](#grafo-de-agentes)
4. [Ciclo de vida de un run](#ciclo-de-vida-de-un-run)
5. [Fuentes y su precedencia](#fuentes-y-su-precedencia)
6. [Fecha de referencia del análisis](#fecha-de-referencia-del-análisis-as_of_date)
7. [Configuración](#configuración)
8. [Uso de la API](#uso-de-la-api)
9. [Interfaz](#interfaz)
10. [Pruebas](#pruebas)
11. [Persistencia: sobrevivir a un reinicio](#persistencia-sobrevivir-a-un-reinicio)
12. [Evaluación del RAG](#evaluación-del-rag)
13. [Decisiones de diseño](#decisiones-de-diseño)
14. [Trazabilidad de la rúbrica](#trazabilidad-de-la-rúbrica)
15. [Sin Docker](#sin-docker)
16. [Limitaciones y próximos pasos](#limitaciones-y-próximos-pasos)
17. [Datos y licencias](#datos-y-licencias)

## Inicio rápido

Requisitos: Docker Desktop (con Compose v2) y dos API keys, de Anthropic y de Voyage AI.

```powershell
Copy-Item .env.example .env     # completá ANTHROPIC_API_KEY, VOYAGE_API_KEY y APPROVAL_API_KEY
.\run.ps1                       # Windows
```

```bash
cp .env.example .env && ./run.sh   # Linux / macOS
```

El script verifica Docker y el `.env` (solo los nombres de las keys: nunca imprime valores), levanta todo con
`docker compose up -d --build`, espera los healthchecks e imprime las URLs:

| Servicio | URL |
|---|---|
| Frontend | http://localhost:8080 |
| API (Swagger) | http://localhost:8000/docs |
| Phoenix (trazas) | http://localhost:6006 |

La primera vez, el servicio `ingest` indexa los PDF de `data/raw/` (unos minutos, con Voyage AI); las siguientes
detecta que ya están indexados y termina enseguida. `.\run.ps1 -Down` apaga el stack y `.\run.ps1 -Logs` muestra
los logs.

## Arquitectura

```mermaid
flowchart LR
    subgraph Cliente
        UI["Frontend<br/>React + Vite + Tailwind<br/>(nginx :8080)"]
    end

    subgraph API["api (FastAPI, :8000)"]
        R["routers /api/v1<br/>Pydantic + problem+json"]
        S["services<br/>RunService · JobStore · EventBus"]
    end

    subgraph Worker["worker"]
        X["run_executor<br/>(mismo código que la API)"]
        G["Grafo LangGraph<br/>supervisor + especialistas"]
        T["tools<br/>búsqueda · cálculos · CRM"]
        RAG["rag<br/>Chroma + BM25 + reranker"]
    end

    subgraph Redis["redis:8 (JSON + Search)"]
        Q[("cola de runs<br/>hash run:* con TTL")]
        ST[("Redis Streams<br/>eventos por run")]
        CK[("checkpoints<br/>AsyncRedisSaver")]
    end

    VS[("vector_store/<br/>Chroma + registro de páginas")]
    LLM["Anthropic<br/>Sonnet 5.5 · Haiku 5.5"]
    EMB["Voyage AI<br/>embeddings + rerank"]
    PHX["Phoenix<br/>(OTLP :6006)"]

    UI -- "REST + SSE (Last-Event-ID)" --> R
    R --> S
    S -- "LPUSH run_id" --> Q
    S -- "XREAD" --> ST
    Q -- "BRPOP (2 s)" --> X
    X --> G --> T --> RAG --> VS
    RAG --> EMB
    G --> LLM
    G <--> CK
    X -- "XADD eventos" --> ST
    X -. "spans" .-> PHX
    R -. "spans" .-> PHX
```

- **Capas** (`backend/`): `domain` (modelos compartidos) ← `core` (configuración, errores, LLM, observabilidad)
  ← `rag` y `tools` ← `agents` (grafo) ← `services` (casos de uso) ← `app` (HTTP) y `worker`. Las reglas de
  dependencia se verifican con un test (`test_architecture.py`): por ejemplo, la API no importa LangGraph y los
  agentes no importan FastAPI. Detalle en [`docs/architecture.md`](docs/architecture.md).
- **La API nunca ejecuta el grafo:** responde `202` con el `run_id` al instante, encola el trabajo y transmite
  los eventos que publica el worker. Así una request lenta del LLM no bloquea el event loop (ver la
  [prueba de carga](#prueba-de-carga)).
- **El frontend no tiene lógica de negocio:** muestra lo que la API ya calculó.

## Grafo de agentes

Generado desde el código con `python scripts/export_graph.py` (`draw_mermaid()` →
[`docs/diagrams/graph.mmd`](docs/diagrams/graph.mmd)). Las flechas punteadas son ruteos condicionales.

```mermaid
graph TD;
	__start__([<p>__start__</p>]):::first
	prepare_run(prepare_run)
	human_approval(human_approval)
	supervisor(supervisor)
	research(research)
	requirements(requirements)
	eligibility(eligibility)
	synthesizer(synthesizer)
	validation(validation)
	propose_action(propose_action)
	execute_action(execute_action)
	__end__([<p>__end__</p>]):::last
	__start__ --> prepare_run;
	eligibility --> supervisor;
	human_approval -.-> __end__;
	human_approval -.-> execute_action;
	human_approval -.-> supervisor;
	prepare_run -.-> human_approval;
	prepare_run -.-> supervisor;
	propose_action -.-> __end__;
	propose_action -.-> human_approval;
	requirements --> supervisor;
	research --> supervisor;
	supervisor -.-> eligibility;
	supervisor -.-> propose_action;
	supervisor -.-> requirements;
	supervisor -.-> research;
	supervisor -.-> synthesizer;
	supervisor -.-> validation;
	synthesizer --> supervisor;
	validation --> supervisor;
	execute_action --> __end__;
	classDef default fill:#f2f0ff,line-height:1.2
	classDef first fill-opacity:0
	classDef last fill:#bfb6fc
```

| Nodo | Modelo | Qué hace |
|---|---|---|
| `prepare_run` | — | Reinicia el estado del turno y estima el costo. Si supera `HITL_COST_THRESHOLD_USD`, pide aprobación antes de gastar. |
| `supervisor` | Sonnet 5.5 | Decide el próximo paso con salida estructurada (`Literal` + `path_map` explícito). Guardrails: `MAX_STEPS`, `MAX_REVISIONS` y `RECURSION_LIMIT`. |
| `research` | Haiku 5.5 | Busca en pliegos y normativa con herramientas (vectorial, BM25 para referencias exactas, lectura de página). |
| `requirements` | Haiku 5.5 | Extrae los requisitos del pliego con citas literales verificadas; completa la apertura desde el portal si el pliego no la trae. |
| `eligibility` | Haiku 5.5 | Cruza cada requisito con el perfil de la empresa usando herramientas deterministas (plazos, garantías, experiencia). El puntaje lo calcula código. |
| `synthesizer` | Sonnet 5.5 | Redacta la respuesta con citas (streaming token a token). |
| `validation` | reglas + Haiku 5.5 | Reglas deterministas (cada cita y cada número existen en las fuentes; datos del portal exactos) y un juez LLM. Si falla, pide reescribir. |
| `propose_action` / `human_approval` / `execute_action` | — | Proponen registrar la oportunidad en el CRM, pausan con `interrupt()` y la ejecutan solo si una persona la aprueba. |

## Ciclo de vida de un run

```mermaid
stateDiagram-v2
    [*] --> PENDING: POST /threads/{id}/runs (202)
    PENDING --> RUNNING: un worker lo toma (lease)
    RUNNING --> AWAITING_APPROVAL: interrupt() (costo o registro)
    AWAITING_APPROVAL --> PENDING: POST /runs/{id}/approval
    RUNNING --> DONE: respuesta validada
    RUNNING --> REJECTED: una persona rechazó la aprobación
    RUNNING --> FAILED: excepción, timeout o servicio caído
    PENDING --> CANCELLED: POST /runs/{id}/cancel
    RUNNING --> CANCELLED: POST /runs/{id}/cancel
    AWAITING_APPROVAL --> CANCELLED: POST /runs/{id}/cancel
    DONE --> [*]
    REJECTED --> [*]
    FAILED --> [*]
    CANCELLED --> [*]
```

- Las transiciones se validan y son atómicas (`WATCH`/`MULTI` en Redis): dos aprobaciones simultáneas no
  pueden ganar las dos. Hay **un solo run activo por conversación** (`409` si no).
- Al reanudar después de aprobar, el run vuelve a `PENDING` y cualquier worker lo retoma **desde el checkpoint**
  con `Command(resume=...)`, aunque la API o el worker se hayan reiniciado en el medio.
- Si un worker muere a mitad de un run, su lease vence; al arrancar, el worker reencola los runs `RUNNING` sin lease y
  los retoma desde el último checkpoint ([ADR 0009](docs/adr/0009-ejecucion-de-runs.md)).

## Fuentes y su precedencia

| Fuente | Cita | Precedencia |
|---|---|---|
| Texto del pliego (PDF de COMPR.AR) | `[pliego-inpi-2026-101-0006 p.5]` | 1 (manda) |
| Datos del portal COMPR.AR (`data/raw/pliegos/metadata.csv`) | `[COMPR.AR 101-0006-LPR26 (metadata.csv)]` | 2 |
| Normativa (Decreto 1030/2016 y otras) | `[compendio-onc-2023 p.86]` | — |
| Redacción del LLM | — | 3 (nunca prevalece) |

Del portal se toman la **fecha de apertura** ("Fecha y hora acto de apertura") y el **monto estimado**, solo
cuando el pliego no los trae. Si el pliego y el portal no coinciden, manda el pliego y el conflicto queda
registrado. El **monto adjudicado** se usa solo como *"monto adjudicado (referencia histórica)"*, nunca como monto
estimado. El validador comprueba que todo valor citado del portal coincida **exactamente** con el CSV. Detalle:
[ADR 0010](docs/adr/0010-portal-y-fecha-de-referencia.md).

## Fecha de referencia del análisis (`as_of_date`)

Las 12 licitaciones del corpus **ya cerraron** (aperturas de 2024 a 2026). Para analizarlas como si estuvieran
abiertas, cada run acepta una fecha de referencia opcional:

- Los plazos (días hasta la apertura, vigencia de certificaciones, antigüedad de antecedentes) se miden contra
  esa fecha. Sin `as_of_date`, contra hoy.
- Si la apertura ya pasó respecto de la fecha de referencia, la respuesta lo dice claramente (**"Proceso
  cerrado: análisis retrospectivo"**) y el plazo vencido **no** cuenta como incumplimiento de la empresa: no
  baja el puntaje ni cambia la recomendación.
- El smoke test y la demo usan `as_of_date = apertura − 7 días` (de `metadata.csv`).

## Configuración

Todo sale del `.env` (copiá `.env.example`). Las keys se leen como `SecretStr` y nunca aparecen en logs, trazas ni
en el frontend ([ADR 0007](docs/adr/0007-config-and-secrets.md)). Las más importantes:

| Variable | Default | Para qué |
|---|---|---|
| `ANTHROPIC_API_KEY` | — (obligatoria) | LLM principal. |
| `VOYAGE_API_KEY` | — (obligatoria) | Embeddings (`input_type="document"` al indexar, `"query"` al consultar) y reranking. |
| `APPROVAL_API_KEY` | — | Protege `POST /runs/{id}/approval` (header `X-Approval-Key`). Sin ella, aprobar responde `401`. |
| `SUPERVISOR_MODEL` / `SYNTHESIZER_MODEL` | `claude-sonnet-5-5` | Supervisor y redacción. |
| `SPECIALIST_MODEL` / `JUDGE_MODEL` | `claude-haiku-5-5` | Especialistas y juez. Nunca se pasa `temperature`. |
| `LLM_PROVIDER` | `anthropic` | `openai` es opcional (se importa solo si se elige). |
| `EMBEDDING_MODEL` / `RERANK_MODEL` | `voyage-4` / `rerank-3` | Siempre Voyage AI. |
| `RETRIEVAL_MODE` | `vector` | `bm25`, `vector`, `hybrid` o `hybrid_rerank`; elegido con la evaluación ([ADR 0008](docs/adr/0008-corpus-normativo.md)). |
| `VECTOR_STORE` | `chroma` | `pinecone` opcional (`PINECONE_INDEX`, `PINECONE_NAMESPACE`); se valida la dimensión del índice. |
| `CHECKPOINTER` | `redis` | `redis` (AsyncRedisSaver), `sqlite` (desarrollo) o `memory` (tests). |
| `REDIS_URL` | `redis://localhost:6379/0` | En Docker, `redis://redis:6379/0`. |
| `REDIS_SOCKET_TIMEOUT_S` / `REDIS_BLOCK_TIMEOUT_S` | `5` / `2` | Las lecturas bloqueantes esperan menos que el timeout del socket (si no: "Timeout reading from…"). |
| `WORKER_CONCURRENCY` | `2` | Runs en paralelo por worker. En la API de Docker es `0`: ejecuta solo el servicio `worker`. |
| `RUN_TIMEOUT_S` | `300` | Un run que tarda más termina en `FAILED` (`run_timeout`). |
| `HITL_COST_THRESHOLD_USD` | `0.05` | Por encima de este costo estimado, se pide aprobación antes de ejecutar. |
| `MAX_STEPS` / `MAX_REVISIONS` / `RECURSION_LIMIT` | `14` / `2` / `60` | Guardrails del supervisor. |
| `RATE_LIMIT_RUNS_PER_MINUTE` | `10` | Rate limit por IP en `POST /runs` (`429`). |
| `CORS_ORIGINS` | `http://localhost:5173,http://localhost:8080` | Orígenes del frontend. |
| `ENABLE_FAULT_INJECTION` | `false` | Habilita el header `X-Fault-Injection` (lo usa el smoke test para simular el vector store caído). En el compose el default es `true`; poné `false` en el `.env` para desactivarlo. |
| `OBSERVABILITY_BACKEND` | `phoenix` | `phoenix`, `langsmith` o `none`. Si Phoenix no está, el sistema sigue funcionando. |
| `PHOENIX_COLLECTOR_ENDPOINT` / `PHOENIX_PROJECT_NAME` | `http://localhost:6006` / `licitaciones-intelligence` | Destino de las trazas. |
| `PHOENIX_PUBLIC_URL` | `http://localhost:6006` | URL de Phoenix que abre el navegador ("Ver trazas"); se fija al construir el frontend. |

La lista completa, con comentarios, está en [`.env.example`](.env.example) y en `backend/core/config.py`.

## Uso de la API

La documentación interactiva está en http://localhost:8000/docs. Todos los errores responden en formato
`application/problem+json` con un `request_id` (el mismo que el header `X-Request-ID` y que los logs).

| Método | Ruta | Qué hace |
|---|---|---|
| `POST` | `/api/v1/threads` | Crea una conversación. |
| `GET` | `/api/v1/threads` · `/threads/{id}` · `/threads/{id}/runs` | Lista conversaciones, su historial (desde el checkpointer) y sus runs. |
| `POST` | `/api/v1/threads/{id}/runs` | Hace una pregunta: `202` con el `run_id`. Acepta `licitacion_id`, `as_of_date` e `Idempotency-Key`. |
| `GET` | `/api/v1/runs/{id}` | Estado, respuesta, informe, uso de tokens, costo y `trace_id`. |
| `GET` | `/api/v1/runs/{id}/stream` | Eventos en vivo (SSE). Con `Last-Event-ID` retoma después de ese evento. |
| `POST` | `/api/v1/runs/{id}/approval` | Aprueba o rechaza la pausa (header `X-Approval-Key`). |
| `POST` | `/api/v1/runs/{id}/cancel` | Cancela un run en curso o pausado. |
| `GET` | `/api/v1/documents` · `/documents/{id}/pages/{n}` · `/documents/{id}/pdf` | Documentos indexados, texto de una página (visor de citas) y PDF original. |
| `GET` | `/api/v1/health` · `/api/v1/ready` | Salud de cada componente (Redis y sus módulos, checkpointer, vector store, LLM, Phoenix) y readiness. |

**curl (bash):**

```bash
API=http://localhost:8000/api/v1
THREAD=$(curl -s -X POST $API/threads -H "Content-Type: application/json" -d '{}' | jq -r .thread_id)

RUN=$(curl -s -X POST $API/threads/$THREAD/runs -H "Content-Type: application/json" \
  -d '{"message": "¿Nos conviene presentarnos? ¿Cumplimos los requisitos?",
       "licitacion_id": "pliego-inpi-2026-101-0006", "as_of_date": "2026-08-27"}' | jq -r .run_id)

curl -N $API/runs/$RUN/stream                      # eventos en vivo (Ctrl+C para cortar)
curl -s $API/runs/$RUN | jq '.status, .pending_action.motivo'

curl -s -X POST $API/runs/$RUN/approval -H "Content-Type: application/json" \
  -H "X-Approval-Key: $APPROVAL_API_KEY" -d '{"approved": true, "approver": "maria.gomez"}'

curl -s $API/runs/$RUN | jq '.status, .result.eligibility.recomendacion, .result.eligibility.puntaje, .usage.cost_usd'
```

**PowerShell:**

```powershell
$api = "http://localhost:8000/api/v1"
$thread = (Invoke-RestMethod -Method Post "$api/threads" -ContentType "application/json" -Body "{}").thread_id

$body = @{ message = "¿Nos conviene presentarnos? ¿Cumplimos los requisitos?"
           licitacion_id = "pliego-inpi-2026-101-0006"; as_of_date = "2026-08-27" } | ConvertTo-Json
$run = (Invoke-RestMethod -Method Post "$api/threads/$thread/runs" -ContentType "application/json; charset=utf-8" `
         -Body ([Text.Encoding]::UTF8.GetBytes($body))).run_id

# Esperar la pausa (costo o registro) y aprobarla
do { Start-Sleep 3; $r = Invoke-RestMethod "$api/runs/$run" } while ($r.status -in "PENDING", "RUNNING")
$aprobacion = @{ approved = $true; approver = "maria.gomez" } | ConvertTo-Json
Invoke-RestMethod -Method Post "$api/runs/$run/approval" -ContentType "application/json" `
  -Headers @{ "X-Approval-Key" = $env:APPROVAL_API_KEY } -Body $aprobacion

(Invoke-RestMethod "$api/runs/$run").result.eligibility | Select-Object recomendacion, puntaje
```

## Interfaz

El frontend (React + TypeScript + Tailwind) es una capa delgada sobre la API: no tiene lógica de negocio, y todo
lo que muestra (veredicto, puntaje, requisitos, citas, costo) ya lo calculó el backend.

**Una consulta, paso a paso:**

1. **Nueva consulta:** escribís la pregunta y, si querés, elegís la licitación y la fecha de referencia ("Analizar
   al"). Con una fecha anterior a la apertura se ve el análisis completo de un proceso que ya cerró.
2. **Aprobación del costo:** si el análisis estimado supera el umbral (USD 0,05), aparece una tarjeta para aprobarlo
   antes de que se gaste nada.
3. **En vivo:** el recorrido de los agentes avanza paso a paso y la respuesta se escribe token a token.
4. **Dictamen:** el veredicto con su puntaje, el resumen con sus citas y la tabla de requisitos (cumple, no cumple o
   sin datos) con la evidencia de cada uno.
5. **Verificar:** al hacer clic en una cita, el visor de la derecha abre esa página del pliego o de la normativa con
   el fragmento resaltado.
6. **Registrar la oportunidad:** si la recomendación lo permite, una segunda tarjeta pide aprobación para cargarla
   en el CRM. La decisión queda registrada con quién la tomó.

**Qué tiene cada parte:**

- **Barra lateral:** las consultas agrupadas en Hoy, Esta semana y Anteriores. Cada una se titula por su
  licitación (objeto abreviado + organismo, desde `metadata.csv`) o, si no tiene, por su primera pregunta.
- **Recorrido de los agentes:** un paso por agente, en vivo por SSE, con su duración y sus herramientas
  ("12 búsquedas, 4 lecturas"). "Ver herramientas usadas" despliega el detalle.
- **Dictamen:** el veredicto y el puntaje (solo si hubo análisis de elegibilidad), el resumen que llega token
  a token, la tabla de requisitos con su evidencia y el pie con la validación, las llamadas al modelo, el costo
  y el enlace a la traza en Phoenix.
- **Visor de fuentes:** una pestaña por cita. La página se muestra como una hoja, con el número GDE del
  documento y el fragmento citado resaltado. El fragmento se busca normalizando espacios, saltos de línea y
  guiones de corte; si no aparece literal, se marca el párrafo más parecido y la leyenda lo aclara.
- **Aprobación humana:** la key se escribe en un campo y no se guarda. Después de decidir, la tarjeta queda
  como "Registrada" o "Rechazada".
- **Temas:** claro y oscuro (sigue `prefers-color-scheme` si no se eligió uno). La hoja del pliego es papel:
  queda clara en los dos. Tipografías Public Sans y Source Serif 4, empaquetadas con `@fontsource`.
- **Pantallas chicas:** por debajo de 1280 px el visor se abre como panel al tocar una cita; por debajo de
  768 px queda una sola columna y las consultas pasan a un menú.
- **Enlaces directos:** cada conversación se abre con `#/t/<thread_id>`.

En desarrollo: `cd frontend; npm install; npm run dev` (http://localhost:5173, con proxy de `/api` a la API
local).

### Capturas

Tomadas con Playwright en 1600×1090 contra el stack real (`cd frontend; npm run screenshots`). Las capturas de
Phoenix se listan en [`screenshots/README.md`](screenshots/README.md).

| | Claro | Oscuro |
|---|---|---|
| Elegibilidad con una cita abierta | ![](screenshots/frontend/elegibilidad-claro.png) | ![](screenshots/frontend/elegibilidad-oscuro.png) |
| Aprobación pendiente | ![](screenshots/frontend/aprobacion-claro.png) | ![](screenshots/frontend/aprobacion-oscuro.png) |
| Respuesta de normativa | ![](screenshots/frontend/normativa-claro.png) | ![](screenshots/frontend/normativa-oscuro.png) |
| Análisis fallido | ![](screenshots/frontend/fallido-claro.png) | ![](screenshots/frontend/fallido-oscuro.png) |
| Estado vacío | ![](screenshots/frontend/estado-vacio-claro.png) | ![](screenshots/frontend/estado-vacio-oscuro.png) |

## Pruebas

### Tests unitarios

Sin keys, sin `.env`, sin Docker, sin los PDFs y **sin internet**: Redis con fakeredis, LLMs y embeddings
simulados, y el vocabulario de tiktoken incluido en `backend/tests/fixtures/tiktoken/`. En cada push, GitHub
Actions ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)) corre estos mismos controles en una máquina
limpia con Python 3.12 y Node 24, con la red bloqueada durante los tests, y falla si la cobertura del backend baja
del 90 %.

Desde un clon recién descargado (requiere Python 3.12 o superior y Node 22.22, 24.15 o superior, como fija
`frontend/package.json`):

```powershell
# Windows (PowerShell)
py -3.12 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt -r requirements-dev.txt
.venv\Scripts\python.exe -m pytest --cov=backend          # 382 tests
.venv\Scripts\python.exe -m ruff check backend scripts
.venv\Scripts\python.exe -m mypy
cd frontend; npm ci; npm test; npm run build               # 35 tests (Vitest) y build de producción
```

```bash
# Linux / macOS
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt -r requirements-dev.txt
.venv/bin/python -m pytest --cov=backend
cd frontend && npm ci && npm test && npm run build
```

Los tests no corren dentro del contenedor `api`: la imagen de producción no instala las dependencias de
desarrollo (pytest, ruff, mypy).

Cobertura del backend (sin contar los tests): **94,9 %**. Por paquete: `agents` 97,6 %, `rag` 94,6 %,
`services` 89,7 %, `app` 97,0 %, `tools` 99,6 %, `core` 95,1 %.

Cubren, entre otros: chunking y limpieza, el tokenizador de BM25, el recuperador híbrido sobre un vector store en
memoria, las herramientas de cálculo, los validadores Pydantic, el ruteo y los guardrails del supervisor, el HITL
(aprobar, rechazar y reanudar), las transiciones de estado, el `FAILED` ante excepciones y timeouts, los
endpoints (`202`, `404`, `409`, `401` y problem+json), el SSE con `Last-Event-ID`, la persistencia del
checkpointer, las reglas de capas y el contrato entre el frontend y la API.

### Smoke test (de punta a punta, con LLMs reales)

```powershell
.venv\Scripts\python.exe scripts\check_llm_schemas.py   # los esquemas de salida estructurada compilan (< USD 0,01)
.venv\Scripts\python.exe scripts\smoke_test.py          # 7 casos -> docs/smoke_results.md (~USD 0,45)
```

Resultado de la última corrida ([`docs/smoke_results.md`](docs/smoke_results.md)): **7/7 casos OK**, USD 0,45 en
total.

| # | Caso | Estado | Latencia | Costo |
|---|---|---|---:|---:|
| 1 | Elegibilidad completa (fecha de referencia: apertura − 7 días) | REJECTED (registro rechazado a propósito) | 136 s | USD 0,087 |
| 2 | Normativa | DONE | 67 s | USD 0,052 |
| 3 | Comparación de dos licitaciones | DONE | 184 s | USD 0,136 |
| 4 | HITL aprobado (registro en el CRM) | DONE | 124 s | USD 0,077 |
| 5 | Fuera de alcance | DONE | 4 s | USD 0,006 |
| 6 | Falla forzada del vector store | FAILED, traza en ERROR | 7 s | USD 0,005 |
| 7 | Proceso cerrado sin fecha de referencia | REJECTED, "análisis retrospectivo" | 116 s | USD 0,091 |

**Verlas en Phoenix:** el script imprime el proyecto (`licitaciones-intelligence`) y el rango horario de la
corrida, y el reporte trae el `trace_id` de cada caso. En http://localhost:6006 → proyecto → filtrá por ese
rango. El `session.id` de cada traza es el `thread_id`, y el caso 6 queda con su span raíz `run.execute` en
**ERROR** con la excepción adjunta.

### Trazas en Phoenix

Capturas de la corrida del smoke test y de la prueba de carga del 20/12/2026 (proyecto `licitaciones-intelligence`).
Cada tramo de ejecución de un run es una traza `run.execute`; las de un mismo run comparten el `run_id` y las de
una conversación, el `session.id`.

| Qué muestra | Captura |
|---|---|
| **Lista de trazas** con su estado, latencia, tokens y costo. | ![](screenshots/phoenix-lista-trazas.png) |
| **Árbol de una traza:** `run.execute` → job store → nodos del grafo → herramientas → llamadas al LLM. | ![](screenshots/phoenix-arbol-traza.png) |
| **Reanudación después de la aprobación humana:** el evento `hitl.resume` con quién aprobó, y los nodos `human_approval` → `execute_action` → `registrar_oportunidad`. | ![](screenshots/phoenix-hitl.png) |
| **Costo y metadatos del run:** `run.cost_usd`, `run.status`, `run_id`, `request_id` y `session.id` (el `thread_id`). | ![](screenshots/phoenix-costo.png) |
| **Latencia durante la prueba de carga:** percentiles por minuto y las trazas ordenadas por latencia (la más larga, 1 min 44 s y 260 mil tokens). | ![](screenshots/phoenix-latencia-p95.png) |
| **Run FAILED** (caso 6, vector store caído a propósito): la traza en estado **Error**, con la excepción y su stack trace como evento del span. | ![](screenshots/phoenix-run-failed.png) |
| **Sesiones:** las trazas agrupadas por conversación (`session.id` = `thread_id`). | ![](screenshots/phoenix-session.png) |

### Una ejecución en vivo, seguida por su `trace_id`

Una consulta real del 22/12/2026, de punta a punta: “¿Qué plazo de mantenimiento de oferta fija el Decreto
1030/2016?” (`run_0b9ee91253254cfa89bc126416891376`, 32 s, 8 llamadas al modelo, USD 0,030). El mismo
**`trace_id f0496940d74b0954a4eed66d7fee1b06`** aparece en la interfaz mientras el run se ejecuta, en la respuesta
terminada, en la API y en Phoenix. La interfaz lo muestra desde que la ejecución arranca: el worker lo guarda en el
run antes de publicar `run.started`.

| Paso | Captura |
|---|---|
| **1. En curso:** el supervisor ya decidió, el investigador está buscando en la normativa y el `trace_id` ya está en el pie. | ![](screenshots/vivo/1-en-curso.png) |
| **2. Terminada:** la respuesta con sus citas, validada por reglas y juez, con el costo y el mismo `trace_id`. | ![](screenshots/vivo/2-terminado.png) |
| **3. En la API:** `GET /api/v1/runs/{run_id}` devuelve el `trace_id` (resaltado), junto con el `request_id` y el uso de tokens por modelo. | ![](screenshots/vivo/3-api-run.png) |
| **4. En Phoenix:** esa traza, con el mismo ID en el encabezado, el árbol `run.execute` → supervisor → research → herramientas → LLM, y el `run_id` y el `request_id` en los metadatos. | ![](screenshots/vivo/4-phoenix-traza.png) |

Para repetirlo: con el stack levantado, `cd frontend; npm run screenshots:vivo`. Ojo: a diferencia de
`npm run screenshots`, este script **crea un run real** (unos centavos de dólar).

### Prueba de carga

```powershell
.venv\Scripts\python.exe scripts\load_test.py           # 5 runs concurrentes -> docs/load_results.md
```

| Métrica | Valor |
|---|---|
| Runs | 5 concurrentes, los 5 en DONE |
| Latencia p50 / p95 | 107 s / 195 s |
| Costo total / promedio por run | USD 0,32 / USD 0,063 |
| `/health` durante la carga (p50 / p95 / máx) | 20,5 / 25,8 / 48,9 ms (410 consultas, 0 fallidas) |

Si alguna llamada síncrona bloqueara el event loop, `/health` tardaría lo mismo que un run. Con decenas de
milisegundos mientras corren 5 análisis, la API sigue atendiendo.

## Persistencia: sobrevivir a un reinicio

El estado de cada conversación vive en el checkpointer (`AsyncRedisSaver` sobre `redis:8`, con volumen y
`appendonly`), y los runs en hashes de Redis. Ningún proceso guarda estado propio.

**En los tests:**
- `test_conversacion_y_run_pausado_sobreviven_a_un_reinicio`: crea una app, deja un run pausado esperando
  aprobación, la destruye, crea otra desde cero (runtime, grafo y conexión nuevos) y verifica que el historial
  sigue ahí y que el run se aprueba y termina.
- `test_reanudar_despues_de_un_reinicio_con_sqlite` y `test_recuperacion_tras_un_reinicio`: lo mismo a nivel del
  grafo y del worker (un run que quedó `RUNNING` cuando el worker murió se recupera).

**A mano, con el stack:**

```powershell
# 1. Hacé una pregunta de elegibilidad en el frontend y dejala esperando la aprobación.
docker compose restart api worker      # 2. Reiniciá la API y el worker
# 3. Recargá el frontend: la conversación y la tarjeta de aprobación siguen ahí. Aprobá: el run se
#    retoma desde el checkpoint, en el mismo run_id, y termina.
```

## Evaluación del RAG

`python scripts/evaluate_rag.py` mide 4 modos de recuperación sobre un golden set de 12 preguntas (6 con
referencias exactas y 6 paráfrasis), con k = 5 y la página como unidad de acierto. Resultado completo:
[`docs/eval_results.md`](docs/eval_results.md).

| Modo | Hit@5 | Recall@5 | Precision@5 | MRR | Latencia |
|---|---|---|---|---|---|
| bm25 | 0,417 | 0,375 | 0,100 | 0,243 | 7 ms |
| **vector** (elegido) | **0,917** | **0,875** | **0,267** | 0,690 | 419 ms |
| hybrid (RRF) | 0,583 | 0,583 | 0,167 | 0,354 | 547 ms |
| hybrid + rerank | 0,917 | 0,875 | 0,267 | 0,750 | 982 ms |

La regla se fijó **antes** de medir: el reranker queda por defecto solo si mejora Recall y MRR sin empeorar
ninguna métrica en ningún tipo de pregunta. Empata en Recall y empeora el MRR de las paráfrasis, así que queda
el vectorial, y BM25 se ofrece aparte como herramienta para referencias exactas ("artículo 78"). No se ajustaron
pesos contra el golden set. El análisis de por qué el híbrido rinde menos está en
[ADR 0008](docs/adr/0008-corpus-normativo.md).

## Decisiones de diseño

| ADR | Decisión |
|---|---|
| [0001](docs/adr/0001-vector-store.md) | Vector store: Chroma por defecto, Pinecone opcional detrás de una interfaz. |
| [0002](docs/adr/0002-checkpointer.md) | Checkpointer: AsyncRedisSaver sobre `redis:8`, con fallback a AsyncSqliteSaver. |
| [0003](docs/adr/0003-streaming-sse-redis-streams.md) | Streaming: SSE alimentado por Redis Streams, con reconexión por `Last-Event-ID`. |
| [0004](docs/adr/0004-frontend.md) | Frontend: React + Vite + TypeScript como capa delgada servida por nginx. |
| [0005](docs/adr/0005-pdf-loader.md) | Loader de PDF: pypdf (BSD) en lugar de PyMuPDF (AGPL). |
| [0006](docs/adr/0006-domain-package.md) | Paquete `backend/domain` para los modelos compartidos entre capas. |
| [0007](docs/adr/0007-config-and-secrets.md) | Configuración con pydantic-settings y secretos como `SecretStr`. |
| [0008](docs/adr/0008-corpus-normativo.md) | Rangos del compendio normativo y recuperación vectorial por defecto. |
| [0009](docs/adr/0009-ejecucion-de-runs.md) | Cola en Redis, executor compartido, un run activo por thread, FAILED ante cualquier falla. |
| [0010](docs/adr/0010-portal-y-fecha-de-referencia.md) | Datos del portal como fuente citable y fecha de referencia `as_of_date`. |

## Trazabilidad de la rúbrica

| Criterio (peso) | Dónde se cumple |
|---|---|
| **Arquitectura y coherencia (30 %)** | Un solo flujo RAG → agentes → API → LLM ([Arquitectura](#arquitectura)). Capas con reglas de dependencia verificadas por `backend/tests/unit/test_architecture.py`. Grafo con supervisor y ruteo tipado (`backend/agents/graph.py`, `supervisor.py`). Herramientas deterministas para todo cálculo (`backend/tools/`). [`docs/architecture.md`](docs/architecture.md). |
| **Robustez técnica (25 %)** | async/await de punta a punta (`redis.asyncio`, `httpx.AsyncClient`, SDKs asíncronos; la prueba de carga lo demuestra con `/health`). Pydantic en todas las entradas y salidas de la API (`backend/app/schemas/`) y de las herramientas (`*Args`). Errores problem+json, idempotencia, rate limit, timeouts, reintentos, `FAILED` ante cualquier falla, validación de citas y del portal (`backend/agents/validation.py`). |
| **Persistencia y observabilidad (20 %)** | Checkpointer en Redis que sobrevive a reinicios ([Persistencia](#persistencia-sobrevivir-a-un-reinicio)). Phoenix con OpenInference: árbol agente → herramienta → retriever → LLM, `session.id`, `run_id`, `request_id`, HITL y estado final (`backend/core/observability.py`). Logs JSON con `run_id` y `request_id`. Smoke y load test con sus trazas. |
| **Documentación y despliegue (15 %)** | Este README, `docs/architecture.md`, 10 ADRs, diagramas Mermaid (arquitectura, grafo, estados). Arranque con un comando (`run.ps1` / `run.sh` + `docker-compose.yml`), Dockerfiles multi-stage con usuario no root. |
| **Entorno y estándares (10 %)** | Python 3.12+ (`pyproject.toml`; verificado con 3.13 local y 3.12 en Docker), `requirements.txt` y `requirements-dev.txt` con rangos, `.env.example`, ruff y mypy sin errores, sin `print` en el backend, 382 tests con 94,9 % de cobertura. |

## Sin Docker

Para desarrollar el backend sin construir imágenes (Redis sí necesita los módulos JSON y Search de `redis:8`):

```powershell
docker run -d --name redis -p 6379:6379 redis:8           # o Redis Cloud: REDIS_URL=rediss://...
py -3.12 -m venv .venv; .venv\Scripts\activate
pip install -r requirements.txt -r requirements-dev.txt
python scripts\ingest.py                                  # indexa data/raw (una vez)
uvicorn backend.app.main:app --reload --port 8000         # con WORKER_CONCURRENCY>0 la API ejecuta los runs
python -m backend.worker.worker                            # opcional: worker aparte (WORKER_CONCURRENCY=0 en la API)
cd frontend; npm install; npm run dev                      # http://localhost:5173
```

Phoenix es opcional: sin él, el sistema funciona igual y solo se pierden las trazas
(`docker run -d -p 6006:6006 arizephoenix/phoenix:23.2.0` para tenerlas). Sin Redis Stack se puede usar
`CHECKPOINTER=sqlite`, pero los runs y los eventos igual necesitan Redis.

## Limitaciones y próximos pasos

**Limitaciones conocidas:**
- **Variación entre corridas:** el mismo pliego puede dar puntajes distintos (por ejemplo 90, 75 o 62 para INPI),
  porque la extracción de requisitos depende del LLM. La recomendación fue estable en las pruebas, pero el
  puntaje no.
- **Latencia:** un análisis de elegibilidad completo tarda 2 a 4 minutos (p95 de 195 s en la carga).
- **Golden set chico:** 12 preguntas alcanzan para elegir un modo de recuperación, no para medir con precisión
  diferencias pequeñas. Una paráfrasis (q08) no la encuentra ningún modo.
- **Citas de la normativa sin texto literal:** la respuesta cita la página, pero no guarda el fragmento, así que
  el visor abre la página sin resaltado.
- **Chroma compartido:** la API, el worker y la ingesta abren el mismo directorio. Funciona porque la ingesta
  termina antes de que arranquen los demás, pero para escribir en paralelo conviene Pinecone o un servidor de
  Chroma.
- **El CRM es simulado:** "registrar la oportunidad" escribe en una lista de Redis (`CRM_OUTBOX_KEY`).
- **Una sola empresa:** el perfil está en un JSON; no hay usuarios ni permisos más allá de la key de aprobación.

**Próximos pasos:**
1. Estabilizar el puntaje: extracción con votación (dos o tres extracciones y quedarse con lo que coincide) o
   cachear los requisitos por pliego, que no cambian.
2. Ampliar el golden set (más pliegos y preguntas de requisitos) y agregar evaluación de las respuestas
   completas, no solo de la recuperación.
3. Guardar el fragmento literal de cada cita de la normativa para resaltarlo en el visor.
4. Prompt caching de Anthropic para el contexto del pliego, que se repite entre agentes del mismo run.
5. Autenticación de usuarios y un CRM real detrás de la misma herramienta.

## Datos y licencias

- **Pliegos:** 12 documentos públicos de procesos de contratación de la Administración Pública Nacional,
  publicados en COMPR.AR (https://comprar.gob.ar) en cumplimiento del Decreto 1030/2016 y la Ley 27.275 de acceso
  a la información pública. Se usan sin modificaciones, con fines educativos y citando su fuente.
- **Normativa:** compendio de la Oficina Nacional de Contrataciones (Decreto 1023/2001, Decreto 1030/2016 y
  normas complementarias), documento público oficial.
- **Datos del portal:** `data/raw/pliegos/metadata.csv`, copiados a mano de la ficha de cada proceso.
- **Empresa ficticia:** "Andes Tecnología S.A." y todos sus datos son inventados.
- Los documentos se descargan **a mano**; el sistema no hace scraping. Los PDF no se versionan:
  [`data/SOURCES.md`](data/SOURCES.md) indica de dónde bajar cada uno, con su número de proceso y de documento GDE.
- Código: licencia del autor, con fines educativos. Dependencias principales: LangGraph, LangChain, FastAPI,
  Chroma, pypdf (BSD), React, Tailwind (MIT); tipografías Public Sans y Source Serif 4 (SIL Open Font License).
