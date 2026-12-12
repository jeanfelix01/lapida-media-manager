# Registra a tarefa agendada "MediaManager", que sobe o web frontend
# automaticamente quando o usuario faz logon e o mantem rodando
# (via run-service.ps1). Rode uma vez no PowerShell:
#   .\web\install-service.ps1
#
# A tarefa roda na sessao interativa do usuario (nao como servico do
# Windows) porque unidades mapeadas como Y: (RaiDrive) so existem nela.

$ErrorActionPreference = "Stop"

$taskName = "MediaManager"
$webDir = Split-Path -Parent $MyInvocation.MyCommand.Definition
$runner = Join-Path $webDir "run-service.ps1"
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name  # works over SSH too (USERDOMAIN is WORKGROUP there)

$action = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$runner`"" `
    -WorkingDirectory $webDir
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew `
    -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1)

Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger `
    -Principal $principal -Settings $settings -Force | Out-Null
Write-Host "Tarefa '$taskName' registrada para $user." -ForegroundColor Green

Start-ScheduledTask -TaskName $taskName
Write-Host "Tarefa iniciada. Logs em $(Join-Path $webDir 'logs\server.log')" -ForegroundColor Green
