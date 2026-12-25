#!/usr/bin/env bash
# Prove, on the running Compose stack, that one payment can be followed from the API to the
# webhook in a single trace, and that Prometheus and the Grafana dashboard work.
# Run after infra/check_compose_health.sh (CI does); it leaves the stack running.
set -euo pipefail
cd "$(dirname "$0")/.."
COMPOSE=(docker compose --env-file .env -f infra/docker-compose.yml)

out=$(python3 scripts/observability_smoke.py) || { echo "$out"; "${COMPOSE[@]}" logs --no-color --tail=60; exit 1; }
echo "$out"
payment=$(tail -n 1 <<<"$out")
sleep 6   # finished spans are written in batches, at most 5 seconds apart
"${COMPOSE[@]}" logs --no-color --no-log-prefix payments-api outbox-relay webhook-dispatcher |
  python3 scripts/show_trace.py --payment "$payment" \
    --require payments-api,outbox-relay,webhook-dispatcher
