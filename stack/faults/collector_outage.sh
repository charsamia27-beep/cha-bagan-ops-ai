#!/usr/bin/env bash
# R7 fault 3: stop the Collector for N seconds (default 90), then start it again.
set -euo pipefail
cd "$(dirname "$0")/.."
S="${1:-90}"
echo "stopping otel-collector for ${S}s"; docker compose -f docker-compose.yml stop otel-collector
sleep "$S"; docker compose -f docker-compose.yml start otel-collector; echo "otel-collector is back"
