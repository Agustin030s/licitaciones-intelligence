<#
.SYNOPSIS
    Levanta todo el sistema con un solo comando (Windows / PowerShell 7+ o Windows PowerShell 5.1).

.DESCRIPTION
    1. Verifica Docker (instalado y con el daemon corriendo) y el .env (con las keys obligatorias).
    2. docker compose up -d --build  (redis, phoenix, ingest, api, worker y frontend).
    3. Espera los healthchecks (la API responde /api/v1/ready) y muestra las URLs.

.EXAMPLE
    ./run.ps1            # levanta o actualiza el stack
    ./run.ps1 -Down      # lo apaga (los datos quedan en los volúmenes)
    ./run.ps1 -Logs      # sigue los logs de api y worker
#>
[CmdletBinding()]
param(
    [switch]$Down,
    [switch]$Logs,
    [int]$TimeoutSeconds = 300
)

$ErrorActionPreference = 'Stop'
Set-Location -Path $PSScriptRoot

function Write-Paso([string]$texto) { Write-Host "==> $texto" -ForegroundColor Cyan }
function Write-Ok([string]$texto) { Write-Host "    OK  $texto" -ForegroundColor Green }
function Write-Aviso([string]$texto) { Write-Host "    !   $texto" -ForegroundColor Yellow }
function Stop-ConError([string]$texto) { Write-Host "    X   $texto" -ForegroundColor Red; exit 1 }

# --- 1. Docker ---------------------------------------------------------------------------
Write-Paso 'Verificando Docker'
if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    Stop-ConError 'Docker no está instalado. Instalá Docker Desktop: https://docs.docker.com/desktop/setup/install/windows-install/'
}
docker info --format '{{.ServerVersion}}' *> $null
if ($LASTEXITCODE -ne 0) { Stop-ConError 'El daemon de Docker no responde: abrí Docker Desktop y esperá a que diga "Engine running".' }
docker compose version *> $null
if ($LASTEXITCODE -ne 0) { Stop-ConError 'Falta Docker Compose v2 (el comando "docker compose").' }
Write-Ok "Docker $(docker info --format '{{.ServerVersion}}')"

$compose = @('compose')

if ($Down) { Write-Paso 'Apagando el stack'; docker @compose down; exit $LASTEXITCODE }
if ($Logs) { docker @compose logs -f api worker; exit $LASTEXITCODE }

# --- 2. .env -----------------------------------------------------------------------------
Write-Paso 'Verificando el .env'
if (-not (Test-Path '.env')) {
    Copy-Item '.env.example' '.env'
    Stop-ConError 'No había .env: copié .env.example a .env. Completá ANTHROPIC_API_KEY, VOYAGE_API_KEY y APPROVAL_API_KEY y volvé a correr ./run.ps1.'
}
# Lee solo los NOMBRES con valor: los valores (las keys) nunca se imprimen.
$definidas = @{}
foreach ($linea in Get-Content '.env') {
    if ($linea -match '^\s*([A-Z0-9_]+)\s*=\s*(.*)$') { $definidas[$Matches[1]] = $Matches[2].Trim().Trim('"', "'").Length -gt 0 }
}
foreach ($key in 'ANTHROPIC_API_KEY', 'VOYAGE_API_KEY') {
    if (-not $definidas[$key]) { Stop-ConError "Falta $key en el .env (es obligatoria)." }
    Write-Ok "$key definida"
}
if (-not $definidas['APPROVAL_API_KEY']) { Write-Aviso 'APPROVAL_API_KEY vacía: las aprobaciones (HITL) van a responder 401.' }

$pdfs = @(Get-ChildItem -Path 'data/raw' -Recurse -Filter '*.pdf' -ErrorAction SilentlyContinue).Count
if ($pdfs -eq 0) { Write-Aviso 'No hay PDFs en data/raw/: la ingesta no indexará nada (ver data/SOURCES.md).' }
else { Write-Ok "$pdfs PDFs en data/raw/" }

# --- 3. Levantar ---------------------------------------------------------------------------
Write-Paso 'docker compose up -d --build (la primera vez tarda varios minutos)'
docker @compose up -d --build
if ($LASTEXITCODE -ne 0) { Stop-ConError 'docker compose up falló: revisá el mensaje de arriba.' }

# --- 4. Esperar los healthchecks -------------------------------------------------------------
Write-Paso "Esperando a que la API esté lista (hasta $TimeoutSeconds s; la ingesta inicial puede tardar)"
$limite = (Get-Date).AddSeconds($TimeoutSeconds)
$lista = $false
while ((Get-Date) -lt $limite) {
    # Si la ingesta terminó con error, la API nunca arranca: se avisa en lugar de esperar.
    $ingest = docker @compose ps -a --format '{{.Service}} {{.State}} {{.ExitCode}}' ingest 2>$null
    if ($ingest -match 'exited\s+([1-9]\d*)') {
        docker @compose logs --tail 30 ingest
        Stop-ConError "La ingesta falló (código $($Matches[1])). Ver los logs de arriba."
    }
    try {
        $r = Invoke-WebRequest -Uri 'http://localhost:8000/api/v1/ready' -UseBasicParsing -TimeoutSec 3
        if ($r.StatusCode -eq 200) { $lista = $true; break }
    } catch { }
    Start-Sleep -Seconds 3
    Write-Host '.' -NoNewline
}
Write-Host ''
if (-not $lista) {
    docker @compose ps
    Stop-ConError 'La API no quedó lista a tiempo. Revisá: ./run.ps1 -Logs   o   docker compose logs api'
}
Write-Ok 'API lista'

$salud = Invoke-RestMethod -Uri 'http://localhost:8000/api/v1/health' -TimeoutSec 10
foreach ($c in $salud.components.PSObject.Properties) {
    $estado = $c.Value.status
    $color = switch ($estado) { 'up' { 'Green' } 'disabled' { 'Gray' } default { 'Yellow' } }
    Write-Host ("    {0,-16} {1,-9} {2}" -f $c.Name, $estado, $c.Value.detail) -ForegroundColor $color
}

Write-Host ''
Write-Host 'Listo:' -ForegroundColor Green
Write-Host '  Frontend   http://localhost:8080'
Write-Host '  API docs   http://localhost:8000/docs'
Write-Host '  Phoenix    http://localhost:6006'
Write-Host ''
Write-Host 'Pruebas:  .venv\Scripts\python.exe scripts\smoke_test.py   |   .venv\Scripts\python.exe scripts\load_test.py'
