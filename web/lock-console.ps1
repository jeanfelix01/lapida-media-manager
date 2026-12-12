# Locks the screen after an automatic (console) logon, once Lapida is up.
# The PC logs in by itself after a power cut (Sysinternals Autologon) so that Y: (RaiDrive) and the
# Lapida start; this keeps that session locked. Locking does not end the session: the app keeps
# running and RDP takes over the same session. Logons through RDP are left alone.
# Registered by web/install-lock-task.ps1 as the "MediaManager-Lock" logon task.

Add-Type -AssemblyName System.Windows.Forms
if ([System.Windows.Forms.SystemInformation]::TerminalServerSession) {
    exit 0  # RDP logon: do not lock the user's own session
}

# Give the supervisor time to start app.py (and RaiDrive time to mount Y:) before locking.
$deadline = (Get-Date).AddSeconds(120)
while ((Get-Date) -lt $deadline) {
    try {
        $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 5 -Uri "http://127.0.0.1:5000/api/instance"
        if ($r.StatusCode -eq 200) { break }
    } catch { }
    Start-Sleep -Seconds 5
}
Start-Sleep -Seconds 5
rundll32.exe user32.dll,LockWorkStation
