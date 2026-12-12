# Reinicia o painel do Lapida (ex.: apos atualizar scripts).
#   .\web\restart.ps1          -> recusa se houver conversao em andamento
#   .\web\restart.ps1 -Force   -> reinicia mesmo assim (interrompe a conversao)
#
# Encerra o app.py (e toda a arvore: runner/ffmpeg); o supervisor
# run-service.ps1 da tarefa "MediaManager" o inicia de novo.

param(
    [switch]$Force,
    [int]$Port = 5000
)

$ErrorActionPreference = "Stop"
$taskName = "MediaManager"
$baseUrl = "http://localhost:$Port"

function Test-Server {
    try {
        Invoke-RestMethod -Uri "$baseUrl/api/active-job" -TimeoutSec 3 | Out-Null
        return $true
    } catch {
        return $false
    }
}

if (-not $Force) {
    try {
        $active = Invoke-RestMethod -Uri "$baseUrl/api/active-job" -TimeoutSec 5
        if ($active.found -and $active.running) {
            Write-Host "Conversao em andamento (job $($active.job_id), arquivo: $($active.current_file))." -ForegroundColor Yellow
            Write-Host "Nada foi reiniciado. Use -Force para interromper." -ForegroundColor Yellow
            exit 2
        }
    } catch {
        # Servidor fora do ar: nada a interromper.
    }
}

$task = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
if (-not $task) {
    Write-Host "Tarefa '$taskName' nao encontrada. Rode .\web\install-service.ps1 primeiro." -ForegroundColor Red
    exit 1
}

$appProcs = Get-CimInstance Win32_Process -Filter "Name like 'python%'" |
    Where-Object { $_.CommandLine -match 'web[\\/]+app\.py' }
foreach ($p in $appProcs) {
    Write-Host "Encerrando app.py (PID $($p.ProcessId))..."
    & taskkill.exe /T /F /PID $p.ProcessId | Out-Null
}

if ((Get-ScheduledTask -TaskName $taskName).State -ne "Running") {
    Write-Host "Tarefa parada; iniciando..."
    Start-ScheduledTask -TaskName $taskName
}

# Espera o servidor encerrar (se ainda estiver de pe) e voltar.
$deadline = (Get-Date).AddSeconds(60)
Start-Sleep -Seconds 2
while ((Get-Date) -lt $deadline) {
    if (Test-Server) {
        Write-Host "Lapida no ar em $baseUrl" -ForegroundColor Green
        exit 0
    }
    Start-Sleep -Seconds 2
}
Write-Host "Servidor nao respondeu em 60s. Veja web\logs\server.log" -ForegroundColor Red
exit 1
