# Supervisor do Lapida (usado pela tarefa agendada "MediaManager").
# Mantem o web/app.py rodando: se o processo cair ou for encerrado
# (ex.: pelo restart.ps1), ele e iniciado novamente em poucos segundos.
# Logs do servidor: web\logs\server.log
#
# Roda na sessao interativa do usuario porque unidades como Y: (RaiDrive)
# so existem nessa sessao.

$ErrorActionPreference = "Continue"

$webDir = Split-Path -Parent $MyInvocation.MyCommand.Definition
$projectDir = Split-Path -Parent $webDir
$venvPython = Join-Path $projectDir "sickbeard\sickbeard_mp4_automator\.venv\Scripts\python.exe"
$appPy = Join-Path $webDir "app.py"
$logDir = Join-Path $webDir "logs"
$logFile = Join-Path $logDir "server.log"

New-Item -ItemType Directory -Force $logDir | Out-Null

function Get-Python {
    if (Test-Path $venvPython) { return $venvPython }
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    $cmd = Get-Command py -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    return $null
}

function Write-Log([string]$message) {
    $line = "[{0}] [supervisor] {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $message
    Add-Content -Path $logFile -Value $line -Encoding UTF8
}

$env:PYTHONUNBUFFERED = "1"
$env:PYTHONIOENCODING = "utf-8"

while ($true) {
    # Rotaciona o log quando passar de 10 MB.
    if ((Test-Path $logFile) -and ((Get-Item $logFile).Length -gt 10MB)) {
        Move-Item -Force $logFile ($logFile + ".1")
    }

    $python = Get-Python
    if (-not $python) {
        Write-Log "Python nao encontrado; nova tentativa em 30s."
        Start-Sleep -Seconds 30
        continue
    }

    Write-Log "Iniciando app.py com $python"
    $proc = Start-Process -FilePath $python -ArgumentList "`"$appPy`"" `
        -WorkingDirectory $webDir -WindowStyle Hidden -PassThru `
        -RedirectStandardOutput ($logFile + ".out") -RedirectStandardError ($logFile + ".err")
    $proc.WaitForExit()

    foreach ($stream in @(($logFile + ".out"), ($logFile + ".err"))) {
        if (Test-Path $stream) {
            Get-Content $stream -Encoding UTF8 | Add-Content -Path $logFile -Encoding UTF8
            Remove-Item -Force $stream -ErrorAction SilentlyContinue
        }
    }
    Write-Log ("app.py terminou (exit={0}); reiniciando em 3s." -f $proc.ExitCode)
    Start-Sleep -Seconds 3
}
