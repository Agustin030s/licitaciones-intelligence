#!/usr/bin/env bash
# Levanta todo el sistema con un solo comando (Linux / macOS / WSL / Git Bash).
#
#   ./run.sh          levanta o actualiza el stack y espera a que la API esté lista
#   ./run.sh down     lo apaga (los datos quedan en los volúmenes)
#   ./run.sh logs     sigue los logs de api y worker
#
# Pasos: verifica Docker y el .env, corre `docker compose up -d --build`, espera los
# healthchecks (/api/v1/ready) e imprime las URLs.
set -euo pipefail
cd "$(dirname "$0")"

TIMEOUT_S="${TIMEOUT_S:-300}"
paso()  { printf '\033[36m==> %s\033[0m\n' "$1"; }
ok()    { printf '\033[32m    OK  %s\033[0m\n' "$1"; }
aviso() { printf '\033[33m    !   %s\033[0m\n' "$1"; }
error() { printf '\033[31m    X   %s\033[0m\n' "$1" >&2; exit 1; }

# --- 1. Docker ---------------------------------------------------------------------------
paso "Verificando Docker"
command -v docker >/dev/null 2>&1 || error "Docker no está instalado: https://docs.docker.com/get-docker/"
docker info >/dev/null 2>&1 || error "El daemon de Docker no responde: ¿está corriendo Docker?"
docker compose version >/dev/null 2>&1 || error "Falta Docker Compose v2 (el comando 'docker compose')."
ok "Docker $(docker info --format '{{.ServerVersion}}')"

COMPOSE=(docker compose)

case "${1:-up}" in
  down) paso "Apagando el stack"; exec "${COMPOSE[@]}" down ;;
  logs) exec "${COMPOSE[@]}" logs -f api worker ;;
  up) ;;
  *) error "Uso: ./run.sh [up|down|logs]" ;;
esac

# --- 2. .env -----------------------------------------------------------------------------
paso "Verificando el .env"
if [[ ! -f .env ]]; then
  cp .env.example .env
  error "No había .env: copié .env.example a .env. Completá ANTHROPIC_API_KEY, VOYAGE_API_KEY y APPROVAL_API_KEY y volvé a correr ./run.sh."
fi
# ¿Tiene valor? (sin imprimirlo nunca: son secretos)
tiene_valor() { grep -Eq "^[[:space:]]*$1[[:space:]]*=[[:space:]]*[\"']?[^\"'[:space:]#]" .env; }
for key in ANTHROPIC_API_KEY VOYAGE_API_KEY; do
  tiene_valor "$key" || error "Falta $key en el .env (es obligatoria)."
  ok "$key definida"
done
tiene_valor APPROVAL_API_KEY || aviso "APPROVAL_API_KEY vacía: las aprobaciones (HITL) van a responder 401."

pdfs=$(find data/raw -type f -iname '*.pdf' 2>/dev/null | wc -l | tr -d ' ')
if [[ "$pdfs" == "0" ]]; then aviso "No hay PDFs en data/raw/: la ingesta no indexará nada (ver data/SOURCES.md)."
else ok "$pdfs PDFs en data/raw/"; fi

# --- 3. Levantar ---------------------------------------------------------------------------
paso "docker compose up -d --build (la primera vez tarda varios minutos)"
"${COMPOSE[@]}" up -d --build || error "docker compose up falló: revisá el mensaje de arriba."

# --- 4. Esperar los healthchecks -------------------------------------------------------------
paso "Esperando a que la API esté lista (hasta ${TIMEOUT_S} s; la ingesta inicial puede tardar)"
limite=$((SECONDS + TIMEOUT_S))
lista=0
while (( SECONDS < limite )); do
  # Si la ingesta terminó con error, la API nunca arranca: se avisa en lugar de esperar.
  estado_ingest=$("${COMPOSE[@]}" ps -a --format '{{.State}} {{.ExitCode}}' ingest 2>/dev/null || true)
  if [[ "$estado_ingest" =~ exited\ ([1-9][0-9]*) ]]; then
    "${COMPOSE[@]}" logs --tail 30 ingest
    error "La ingesta falló (código ${BASH_REMATCH[1]}). Ver los logs de arriba."
  fi
  if curl -fsS -o /dev/null --max-time 3 http://localhost:8000/api/v1/ready; then lista=1; break; fi
  printf '.'; sleep 3
done
echo
if (( ! lista )); then
  "${COMPOSE[@]}" ps
  error "La API no quedó lista a tiempo. Revisá: ./run.sh logs   o   docker compose logs api"
fi
ok "API lista"

# Estado de cada componente (sin depender de jq).
curl -fsS --max-time 10 http://localhost:8000/api/v1/health | python3 -c '
import json, sys
for nombre, c in json.load(sys.stdin)["components"].items():
    print(f"    {nombre:<16} {c[\"status\"]:<9} {c[\"detail\"]}")
' 2>/dev/null || true

echo
printf '\033[32mListo:\033[0m\n'
echo "  Frontend   http://localhost:8080"
echo "  API docs   http://localhost:8000/docs"
echo "  Phoenix    http://localhost:6006"
echo
echo "Pruebas:  python scripts/smoke_test.py   |   python scripts/load_test.py"
