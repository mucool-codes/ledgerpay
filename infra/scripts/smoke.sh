#!/usr/bin/env bash
# Smoke test against the live URL. Usage: smoke.sh http://<host>
# Retries for up to ~3 minutes because containers need a moment to start.
set -uo pipefail
URL=${1:?usage: smoke.sh <base-url>}

check() {
  local path=$1
  for i in $(seq 1 36); do
    code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 "$URL$path" || true)
    if [ "$code" = "200" ]; then echo "ok   $path"; return 0; fi
    echo "wait $path (got $code, try $i/36)"; sleep 5
  done
  echo "FAIL $path"; return 1
}

check /healthz && check /readyz   # readyz: database, Redis and Kafka reachable
