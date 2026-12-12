# Inicia o web frontend do media-manager.
# Rode no PowerShell: .\web\start.ps1

$ErrorActionPreference = "Stop"

$webDir = Split-Path -Parent $MyInvocation.MyCommand.Definition
$projectDir = Split-Path -Parent $webDir
$smaRoot = Join-Path $projectDir "sickbeard\sickbeard_mp4_automator"
$venvPython = Join-Path $smaRoot ".venv\Scripts\python.exe"

# Preferir o python do venv do SMA; senão, o python do sistema.
if (Test-Path $venvPython) {
    $python = $venvPython
} else {
    $python = (Get-Command python -ErrorAction SilentlyContinue).Source
    if (-not $python) {
        $python = (Get-Command python3 -ErrorAction SilentlyContinue).Source
    }
}

if (-not $python) {
    Write-Host "Python nao encontrado. Instale o Python e adicione ao PATH." -ForegroundColor Red
    exit 1
}

Write-Host "Usando Python: $python" -ForegroundColor Cyan

# Garantir Flask instalado no python escolhido.
Write-Host "Verificando dependencias..." -ForegroundColor Cyan
& $python -m pip install -q -r (Join-Path $webDir "requirements.txt")

$env:PYTHONUNBUFFERED = "1"
$env:FLASK_APP = Join-Path $webDir "app.py"

$port = if ($env:PORT) { $env:PORT } else { 5000 }

# Abrir navegador padrao apos breve atraso.
Start-Job -ScriptBlock {
    Start-Sleep -Seconds 2
    Start-Process "http://localhost:$using:port"
} | Out-Null

Write-Host "Iniciando Lapida em http://localhost:$port (rede: http://$port em todas as interfaces)" -ForegroundColor Green
& $python (Join-Path $webDir "app.py")
