# Makes GoWild Scanner start by itself when you sign in to Windows, and starts it now.
#
#   powershell -ExecutionPolicy Bypass -File install-task.ps1            add the task and start it
#   powershell -ExecutionPolicy Bypass -File install-task.ps1 -Remove    stop it and take the task away
#
# It runs as you, with no window. Nothing here needs administrator rights.

param([switch]$Remove)

$ErrorActionPreference = "Stop"
$name = "GoWild Scanner"
$folder = Split-Path -Parent $MyInvocation.MyCommand.Path
$python = Join-Path $folder ".venv\Scripts\pythonw.exe"

if ($Remove) {
    Stop-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $name -Confirm:$false
    Write-Output "Removed the '$name' task. GoWild Scanner will no longer start by itself."
    exit 0
}

if (-not (Test-Path $python)) {
    throw "Set up the Python environment first (see README.md): $python is missing."
}

$me = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$action = New-ScheduledTaskAction -Execute $python -Argument "`"$(Join-Path $folder 'run_local.py')`"" -WorkingDirectory $folder
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $me
$principal = New-ScheduledTaskPrincipal -UserId $me -LogonType Interactive -RunLevel Limited
# No time limit (the default would stop it after 3 days); try again if it ever fails to start.
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -StartWhenAvailable `
    -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)

Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Principal $principal -Settings $settings `
    -Description "Runs the GoWild Scanner server and scanner on this PC (C:\GoWildScanner)." -Force | Out-Null
Start-ScheduledTask -TaskName $name
Write-Output "Added the '$name' task and started it. It will start again each time $me signs in."
