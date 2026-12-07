# One-time setup: creates .venv, installs what the site needs, and writes a first config.yaml.
# Run from this folder:   powershell -ExecutionPolicy Bypass -File .\install.ps1
#   -Locked   install the exact versions in requirements.lock.txt (a known-good GPU stack)
#             instead of the newest that requirements.txt allows.
param([switch]$Locked)
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

if (-not (Get-Command python -ErrorAction SilentlyContinue)) { throw "Python 3.10 or newer was not found. Install it from python.org and tick 'Add to PATH'." }
if (-not (Test-Path .venv)) { python -m venv .venv }
& .\.venv\Scripts\python.exe -m pip install --upgrade pip
$req = if ($Locked) { "requirements.lock.txt" } else { "requirements.txt" }
& .\.venv\Scripts\python.exe -m pip install -r $req

if (-not (Test-Path config.yaml)) {
  # a first config with its own random admin password (the one you paste into /admin)
  $bytes = New-Object byte[] 24
  [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
  $token = [Convert]::ToBase64String($bytes).Replace("+", "-").Replace("/", "_").TrimEnd("=")
  (Get-Content config.example.yaml -Raw).Replace('admin_token: ""', "admin_token: `"$token`"") |
    Set-Content config.yaml -Encoding utf8 -NoNewline
  Write-Host "Wrote config.yaml with a new admin password (server.admin_token). Keep that file private."
}
if (-not (Get-Command ffmpeg -ErrorAction SilentlyContinue)) {
  Write-Warning "ffmpeg was not found, so recordings will be saved as large WAV files. Install it with:  winget install Gyan.FFmpeg"
}
if (-not (Test-Path tools\sim_audio\clip01.wav)) {
  Write-Host "Making the practice speech clips for the simulator..."
  powershell -NoProfile -ExecutionPolicy Bypass -File tools\make_sim_audio.ps1 | Out-Null
}
Write-Host ""
Write-Host "Done. Next:"
Write-Host "  .\start.ps1 -Simulate                                  # try the site with no radio attached: http://localhost:8080"
Write-Host "  .\.venv\Scripts\python tools\list_audio_devices.py     # find the sound input the radio is plugged into -> config.yaml audio.device"
Write-Host "  .\.venv\Scripts\python tools\find_scanner.py           # check a Uniden scanner answers on its serial cable"
Write-Host "  .\start.ps1                                            # run it for real"
Write-Host "  powershell -ExecutionPolicy Bypass -File tools\install_autostart.ps1   # start it by itself at sign-in"
