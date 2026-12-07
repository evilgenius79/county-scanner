# Runs the server in the foreground, for testing. The 'Police Scanner Server' scheduled task does not
# use this; it runs tools\supervise.py.
param(
  [switch]$Simulate,
  [switch]$NoStt,
  [int]$Port = 0
)
Set-Location $PSScriptRoot
$args = @("run.py")
if ($Simulate) { $args += "--simulate" }
if ($NoStt) { $args += "--no-stt" }
if ($Port -gt 0) { $args += @("--port", $Port) }
& .\.venv\Scripts\python.exe @args
