# Windows: 2 API instances + 1 worker + a load balancer (R17).
#   powershell -ExecutionPolicy Bypass -File deploy\run_ha.ps1            # Python LB on :8080 (no Docker needed)
#   powershell -ExecutionPolicy Bypass -File deploy\run_ha.ps1 -Nginx     # nginx in Docker on :8080 (statement's choice)
#   add -Live to read telemetry from the Docker stack (deploy\stack_up.ps1 first)
# Open http://localhost:8080/advanced   (stop: close the windows; nginx: docker compose -f stack/docker-compose.yml --profile ha down)
param([switch]$Nginx, [switch]$Live)
$root = Split-Path -Parent $PSScriptRoot
$tb = if ($Live) { '$env:TELEMETRY_BACKEND="live"; $env:OTEL_EXPORT="1"; ' } else { '' }
$common = '$env:EXECUTION_MODE="worker"; ' + $tb
Start-Process powershell -WorkingDirectory $root -ArgumentList '-NoExit','-Command',($common + '$env:PORT="8001"; $env:INSTANCE_NAME="api-1"; python -m chabagan.app.server')
Start-Process powershell -WorkingDirectory $root -ArgumentList '-NoExit','-Command',($common + '$env:PORT="8002"; $env:INSTANCE_NAME="api-2"; python -m chabagan.app.server')
Start-Process powershell -WorkingDirectory $root -ArgumentList '-NoExit','-Command',($common + '$env:WORKER_ID="worker-1"; python -m chabagan.app.worker')
if ($Nginx) {
  Set-Location $root
  docker compose -f stack/docker-compose.yml --profile ha up -d lb
  Write-Host "nginx load balancer :8080 -> api-1 :8001, api-2 :8002"
} else {
  Start-Process powershell -WorkingDirectory $root -ArgumentList '-NoExit','-Command','python -m chabagan.app.lb'
}
Write-Host "Started api-1 :8001, api-2 :8002, worker-1  ->  http://localhost:8080/advanced"
