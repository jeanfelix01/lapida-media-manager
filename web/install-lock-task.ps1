# Registers the "MediaManager-Lock" task: at logon of the current user, run lock-console.ps1, which
# locks the screen after an automatic console logon (Autologon) and does nothing on RDP logons.
$script = Join-Path $PSScriptRoot "lock-console.ps1"
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name  # works over SSH too (USERDOMAIN is WORKGROUP there)
$action = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$script`""
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 5)
Register-ScheduledTask -TaskName "MediaManager-Lock" -Action $action -Trigger $trigger `
    -Principal $principal -Settings $settings -Force | Out-Null
Get-ScheduledTask -TaskName "MediaManager-Lock" | Select-Object TaskName, State
