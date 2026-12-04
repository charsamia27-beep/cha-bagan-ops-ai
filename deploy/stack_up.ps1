# R7: start the real telemetry stack (Collector, Prometheus, Loki, Tempo) and send every scenario through it.
# Usage (PowerShell, project folder, Docker Desktop running):
#   powershell -ExecutionPolicy Bypass -File deploy\stack_up.ps1
#   powershell -ExecutionPolicy Bypass -File deploy\stack_up.ps1 -Faults      # + split sampler / no exemplars
param([switch]$Faults)
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
if ($Faults) {
  docker compose -f stack/docker-compose.yml -f stack/faults/docker-compose.faults.yml up -d
} else {
  docker compose -f stack/docker-compose.yml up -d
}
Write-Host "waiting 20 s for the stack to start..."
Start-Sleep -Seconds 20
python tools/live_load.py all   # or: python tools/live_load.py core  (I..Q only, faster)
Write-Host "waiting 15 s for the tail-sampling decision..."
Start-Sleep -Seconds 15
python tools/live_load.py status
Write-Host ""
Write-Host "Now start the platform in live mode:"
Write-Host '  $env:TELEMETRY_BACKEND="live"; $env:OTEL_EXPORT="1"; python -m chabagan.app.server'
