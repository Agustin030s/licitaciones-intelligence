# Architecture Decision Records

Cada ADR registra una decisión que cuesta revertir: el contexto, la decisión, las alternativas descartadas y sus consecuencias. Formato: [MADR](https://adr.github.io/madr/) simplificado.

| # | Decisión | Estado |
|---|---|---|
| [0001](0001-vector-store.md) | Vector store: Chroma por defecto, Pinecone opcional detrás de una interfaz | Aceptada |
| [0002](0002-checkpointer.md) | Checkpointer: AsyncRedisSaver sobre `redis:8`, con fallback a AsyncSqliteSaver | Aceptada |
| [0003](0003-streaming-sse-redis-streams.md) | Streaming: SSE alimentado por Redis Streams | Aceptada |
| [0004](0004-frontend.md) | Frontend: React + Vite + TypeScript como capa delgada servida por nginx | Aceptada |
| [0005](0005-pdf-loader.md) | Loader de PDF: pypdf (BSD) en lugar de PyMuPDF (AGPL) | Aceptada |
| [0006](0006-domain-package.md) | Paquete `backend/domain` para los modelos compartidos entre capas | Aceptada |
| [0007](0007-config-and-secrets.md) | Configuración con pydantic-settings y secretos como `SecretStr` | Aceptada |
| [0008](0008-corpus-normativo.md) | RAG: rangos del compendio de la ONC en `secciones.csv` y recuperación vectorial por defecto (BM25 como herramienta aparte) | Aceptada |
| [0009](0009-ejecucion-de-runs.md) | Ejecución de runs: cola en Redis, executor compartido por la API y el worker, un run activo por thread, FAILED ante cualquier falla | Aceptada |
| [0010](0010-portal-y-fecha-de-referencia.md) | Datos del portal COMPR.AR como fuente citable (pliego > portal > LLM) y fecha de referencia `as_of_date` para analizar procesos cerrados | Aceptada |
