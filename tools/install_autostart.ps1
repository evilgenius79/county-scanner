# Start the site by itself whenever this Windows user signs in, and keep it running.
# Run once from the project folder:   powershell -ExecutionPolicy Bypass -File tools\install_autostart.ps1
#   -Remove   take the task away again
# The task runs tools\supervise.py without a window; it starts run.py and restarts it if it stops.
param([string]$TaskName = "Scanner Website", [switch]$Remove)
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
if ($Remove) { Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false; Write-Host "Removed '$TaskName'."; return }
$py = Join-Path $root ".venv\Scripts\pythonw.exe"
if (-not (Test-Path $py)) { throw "Run install.ps1 first: $py was not found." }
$action = New-ScheduledTaskAction -Execute $py -Argument "tools\supervise.py" -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
  -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
Start-ScheduledTask -TaskName $TaskName
Write-Host "'$TaskName' is registered and started. It will start again each time you sign in."
