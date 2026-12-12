<#
Lapida: instalação no Windows (também serve para reparar/reinstalar).
  - confere Git, Python 3.9+ e ffmpeg; oferece instalar os que faltam com o winget
  - baixa o SMA na versão do sickbeard\sma.lock, aplica nossos patches, cria a .venv
  - cria sickbeard\config.ini e secrets.ini a partir dos modelos (nunca sobrescreve)

Uso (PowerShell, na pasta do projeto):
  powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1
#>
$ErrorActionPreference = "Stop"
Set-Location -Path $PSScriptRoot

function Say($msg)  { Write-Host "==> $msg" -ForegroundColor Cyan }
function Warn($msg) { Write-Host "AVISO: $msg" -ForegroundColor Yellow }

function Refresh-Path {
    $machine = [Environment]::GetEnvironmentVariable("Path", "Machine")
    $user = [Environment]::GetEnvironmentVariable("Path", "User")
    $env:Path = "$machine;$user"
}

function Ensure-Tool($command, $wingetId, $label) {
    if (Get-Command $command -ErrorAction SilentlyContinue) { return $true }
    if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
        Warn "$label não encontrado e o winget não está disponível. Instale manualmente e rode de novo."
        return $false
    }
    $answer = Read-Host "$label não encontrado. Instalar com o winget ($wingetId)? [S/n]"
    if ($answer -and $answer.Trim().ToLower() -notin @("s", "sim", "y", "yes")) { return $false }
    winget install --id $wingetId -e --accept-source-agreements --accept-package-agreements
    Refresh-Path
    return [bool](Get-Command $command -ErrorAction SilentlyContinue)
}

if (-not (Ensure-Tool "git" "Git.Git" "Git")) { throw "O Git é necessário (baixar e atualizar o SMA)." }

$python = $null
foreach ($candidate in @("python", "py")) {
    $cmd = Get-Command $candidate -ErrorAction SilentlyContinue
    if ($cmd -and $cmd.Source -notlike "*WindowsApps*") { $python = $cmd.Source; break }
}
if (-not $python) {
    if (Ensure-Tool "python" "Python.Python.3.13" "Python 3") { $python = (Get-Command python).Source }
    else { throw "O Python 3.9+ é necessário." }
}
& $python -c "import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)"
if ($LASTEXITCODE -ne 0) { throw "Python 3.9 ou mais novo é necessário ($(& $python --version))." }

if (-not (Ensure-Tool "ffmpeg" "Gyan.FFmpeg" "ffmpeg")) {
    Warn "ffmpeg/ffprobe fora do PATH: a conversão precisa deles (choco install ffmpeg também serve)."
} elseif ((& ffmpeg -hide_banner -version 2>$null | Select-Object -First 1) -match 'version n?9\.0([.\- ]|$)') {
    Warn "ffmpeg 9.0.x detectado: ele corta o áudio quando uma legenda termina antes do fim. Use 9.1+ ou 8.x."
}
if (-not (Get-Command rclone -ErrorAction SilentlyContinue)) {
    Warn "rclone não encontrado (opcional: só para o fallback do Google Drive)."
}

Say "SMA (sickbeard_mp4_automator) + patches + ambiente virtual"
& $python sickbeard\sma_manager.py install --python $python
if ($LASTEXITCODE -ne 0) { throw "A instalação do SMA falhou (veja as mensagens acima)." }

if (-not (Test-Path "sickbeard\config.ini")) {
    Copy-Item "sickbeard\config.example.ini" "sickbeard\config.ini"
    Say "criado sickbeard\config.ini (ajuste caminhos/plataforma ou use a aba Configurações)"
}
if (-not (Test-Path "secrets.ini")) {
    Copy-Item "secrets.example.ini" "secrets.ini"
    Say "criado secrets.ini (credenciais; preencha pela aba Configurações)"
}
# secrets.ini: só o usuário atual (e o sistema) leem.
$me = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
icacls "secrets.ini" /inheritance:r /grant:r "${me}:(M)" /grant:r "SYSTEM:(F)" | Out-Null

Write-Host ""
Write-Host "Pronto. Para abrir o painel:"
Write-Host "  .\web\start.ps1                      (primeiro plano)"
Write-Host "  .\web\install-service.ps1            (tarefa agendada que sobe com o login)"
Write-Host "e acesse http://localhost:5000"
