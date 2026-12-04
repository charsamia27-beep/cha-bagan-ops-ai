#!/usr/bin/env sh
# Linux/macOS: 2 API instances + 1 worker + load balancer (nginx if installed, else the Python LB).
cd "$(dirname "$0")/.."
export EXECUTION_MODE=worker
PORT=8001 INSTANCE_NAME=api-1 python3 -m chabagan.app.server & A1=$!
PORT=8002 INSTANCE_NAME=api-2 python3 -m chabagan.app.server & A2=$!
WORKER_ID=worker-1 python3 -m chabagan.app.worker & W=$!
if command -v nginx >/dev/null 2>&1; then nginx -c "$(pwd)/deploy/nginx.conf" -g 'daemon off;' & L=$!; else python3 -m chabagan.app.lb & L=$!; fi
echo "api-1=$A1 api-2=$A2 worker=$W lb=$L  ->  http://localhost:8080/advanced"
trap 'kill $A1 $A2 $W $L' INT TERM; wait
