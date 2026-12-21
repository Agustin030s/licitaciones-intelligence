# Imagen del frontend: build de Vite con Node y archivos estáticos servidos por nginx.
# Etiquetas verificadas en Docker Hub el 2026-12-20.

# ---------------------------------------------------------------------------
# Stage 1: build
# ---------------------------------------------------------------------------
FROM node:22-alpine AS build
WORKDIR /app

# Primero solo los manifiestos: si cambia el código pero no las dependencias, Docker
# reutiliza la capa de `npm ci`.
COPY package.json package-lock.json* ./
RUN if [ -f package-lock.json ]; then npm ci; else npm install; fi

COPY . .
# La URL de la API se fija en el build (Vite la incrusta en el bundle). Por defecto es
# relativa: nginx reenvía /api al servicio api. Nunca hay keys en el frontend.
ARG VITE_API_BASE_URL=/api/v1
ENV VITE_API_BASE_URL=${VITE_API_BASE_URL}
# Phoenix se abre en otra pestaña desde el navegador del usuario: URL pública, no la interna.
ARG VITE_PHOENIX_URL=http://localhost:6006
ENV VITE_PHOENIX_URL=${VITE_PHOENIX_URL}
RUN npm run build

# ---------------------------------------------------------------------------
# Stage 2: nginx (usuario no root, puerto 8080)
# ---------------------------------------------------------------------------
FROM nginx:stable-alpine
COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /app/dist /usr/share/nginx/html
# nginx corre como el usuario `nginx` (no root): por eso escucha en 8080 y no en 80.
RUN chown -R nginx:nginx /var/cache/nginx /usr/share/nginx/html \
    && touch /var/run/nginx.pid && chown nginx:nginx /var/run/nginx.pid
USER nginx
EXPOSE 8080
HEALTHCHECK --interval=15s --timeout=3s --retries=3 CMD wget -qO- http://127.0.0.1:8080/ >/dev/null || exit 1
