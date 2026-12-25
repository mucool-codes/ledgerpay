#!/usr/bin/env bash
# Bring the production stack up in order, then prove it works. deploy.sh runs this on the EC2
# host; infra/check_prod_stack.sh runs the same script in CI, so the order is tested before AWS.
# Usage: start_stack.sh <docker compose arguments...>
set -euo pipefail
C=(docker compose "$@")

SERVICES=(mock-acquirer payments-api outbox-relay webhook-dispatcher reconciler)

"${C[@]}" up -d --wait redis kafka
"${C[@]}" run --rm kafka-topics
"${C[@]}" run --rm migrate
"${C[@]}" up -d --no-build --wait --wait-timeout 240 "${SERVICES[@]}"
"${C[@]}" ps
"${C[@]}" exec -T payments-api python -m scripts.smoke_payment
