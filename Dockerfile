# Imagen del backend: la usan los servicios api, worker e ingest (mismo código, distinto comando).
# Multi-stage: el stage "builder" instala las dependencias en un venv; el final copia SOLO ese
# venv y el código. Así la imagen final no lleva compiladores ni caché de pip.

# ---------------------------------------------------------------------------
# Stage 1: dependencias
# ---------------------------------------------------------------------------
FROM python:3.12-slim AS builder

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# build-essential: por si alguna dependencia no publica wheel para la plataforma (p. ej. arm64).
RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential \
    && rm -rf /var/lib/apt/lists/*

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

# Primero solo requirements.txt: si cambia el código pero no las dependencias, Docker
# reutiliza esta capa (la más lenta) y el build tarda segundos.
COPY requirements.txt .
RUN pip install -r requirements.txt

# tiktoken descarga el encoding cl100k_base la primera vez que se usa. Se descarga ACÁ, en el
# build: en runtime el contenedor no depende de internet para chunkear (aprendido en la Fase 2).
ENV TIKTOKEN_CACHE_DIR=/opt/tiktoken
RUN python -c "import tiktoken; tiktoken.get_encoding('cl100k_base')"

# ---------------------------------------------------------------------------
# Stage 2: runtime
# ---------------------------------------------------------------------------
FROM python:3.12-slim

# Sin .pyc, logs sin buffer (se ven al instante en `docker compose logs`).
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH" \
    TIKTOKEN_CACHE_DIR=/opt/tiktoken \
    HF_HUB_DISABLE_TELEMETRY=1

# Usuario sin privilegios: si alguien explotara la app, no sería root dentro del contenedor.
# HOME propio: Voyage descarga su tokenizer de Hugging Face a ~/.cache.
RUN useradd --create-home --uid 1000 app

COPY --from=builder /opt/venv /opt/venv
COPY --from=builder /opt/tiktoken /opt/tiktoken

WORKDIR /app
# Solo lo que el backend necesita. data/ y vector_store/ se montan como volúmenes.
COPY --chown=app:app pyproject.toml ./
COPY --chown=app:app backend ./backend
COPY --chown=app:app scripts ./scripts
RUN mkdir -p /app/data /app/vector_store && chown -R app:app /app/data /app/vector_store

USER app
EXPOSE 8000

# /ready responde 503 si falta Redis, sus módulos o el checkpointer: el compose espera esto.
HEALTHCHECK --interval=15s --timeout=5s --start-period=30s --retries=5 \
    CMD python -c "import httpx, sys; sys.exit(0 if httpx.get('http://localhost:8000/api/v1/ready', timeout=4).status_code == 200 else 1)"

# Un proceso uvicorn. Los runs los ejecutan sus workers in-process (WORKER_CONCURRENCY) y/o el
# servicio `worker` (misma imagen, `python -m backend.worker.worker`).
CMD ["uvicorn", "backend.app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
