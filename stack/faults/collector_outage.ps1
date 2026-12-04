# R7 fault 3: stop the Collector for N seconds during an incident, then bring it back.
# Usage:  powershell -ExecutionPolicy Bypass -File stack\faults\collector_outage.ps1 90
param([int]$Seconds = 90)
$stack = Split-Path -Parent $PSScriptRoot
Write-Host "stopping otel-collector for $Seconds s"
docker compose -f "$stack\docker-compose.yml" stop otel-collector
Start-Sleep -Seconds $Seconds
docker compose -f "$stack\docker-compose.yml" start otel-collector
Write-Host "otel-collector is back"
