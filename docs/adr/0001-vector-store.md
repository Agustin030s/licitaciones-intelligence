# ADR 0001 — Vector store: Chroma por defecto, Pinecone opcional

- **Estado:** Aceptada (Fase 0)
- **Criterios de la rúbrica:** Arquitectura y coherencia, Documentación y despliegue

## Contexto

El sistema tiene que arrancar con **un solo comando** (`run.ps1` / `run.sh`) en la máquina del evaluador, sin cuentas externas fuera de Anthropic y Voyage. A la vez, un despliegue real necesita un vector store gestionado. En las pre-entregas usé los dos: Chroma en el M6 y el M7, Pinecone en la pre-entrega 4 (con un `PineconeRetriever` propio porque `langchain-pinecone` exige `pinecone<8`).

## Decisión

- Una interfaz `VectorStore` (Protocol async) en `backend/rag/vector_store.py`: `upsert`, `query(embedding, k, filters)`, `get_page(doc_id, page)`, `count`, `metadata` y `healthcheck`.
- **Chroma** (`PersistentClient`, en un volumen de Docker) es la implementación por defecto: no necesita cuenta y persiste en disco.
- **Pinecone** (`VECTOR_STORE=pinecone`) con el SDK oficial `pinecone` v11, sin `langchain-pinecone`. El índice y el namespace vienen del `.env`.
- Al abrir el store se valida que **la dimensión del índice coincida con la del modelo de embeddings** y que el modelo guardado en los metadatos de la colección sea el configurado. Si no coinciden, falla con un error claro y no mezcla vectores incompatibles.
- Chroma es síncrono: cada llamada pasa por `asyncio.to_thread` y queda serializada con un lock. En el M6 aprendí que `PersistentClient` falla si se abre desde varios hilos a la vez.

## Alternativas descartadas

- **Solo Pinecone:** obliga al evaluador a tener una cuenta y rompe el arranque con un solo comando.
- **pgvector:** suma un servicio más (Postgres) sin aportar nada a la rúbrica.
- **FAISS en memoria:** no persiste entre reinicios ni se comparte entre la API y el worker.

## Consecuencias

- La API y el worker montan el mismo volumen de Chroma. Escribe solo el servicio `ingest` (one-shot); los demás solo leen.
- El BM25 se construye desde los textos guardados en el store (no desde los PDFs), así los dos recuperadores ven exactamente el mismo corpus.
- Cambiar a Pinecone es cambiar una variable y volver a ejecutar la ingesta.
