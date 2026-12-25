#!/usr/bin/env bash
# Boot the production Compose config on this machine with the same start script the server uses,
# and take a real payment. Needs Docker, not AWS. Used by the `prod-stack` CI job.
set -euo pipefail
cd "$(dirname "$0")/.."

# Throwaway values. The project name keeps this apart from the stack `make up` starts.
export COMPOSE_PROJECT_NAME=ledgerpay-prodcheck LEDGERPAY_IMAGE=ledgerpay:prodcheck AWS_REGION=none
export LEDGERPAY_DATABASE_URL=postgresql+asyncpg://ledgerpay:ledgerpay@postgres:5432/ledgerpay
LEDGERPAY_ADMIN_API_KEY=$(python3 -c 'import secrets; print(secrets.token_hex(20))')
LEDGERPAY_SECRETS_KEY=$(python3 -c 'import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())')
export LEDGERPAY_ADMIN_API_KEY LEDGERPAY_SECRETS_KEY

ARGS=(--env-file /dev/null -f infra/docker-compose.yml -f infra/docker-compose.prod.yml -f infra/docker-compose.prod-ci.yml)
cleanup() {
  status=$?
  if [ "$status" -ne 0 ]; then docker compose "${ARGS[@]}" logs --no-color --tail=80; fi
  docker compose "${ARGS[@]}" down -v --remove-orphans >/dev/null 2>&1 || true
  exit "$status"
}
trap cleanup EXIT

docker build -q -t "$LEDGERPAY_IMAGE" .
docker compose "${ARGS[@]}" up -d --wait postgres
bash infra/scripts/start_stack.sh "${ARGS[@]}"

# An explicit attempt to seed must be refused too.
if docker compose "${ARGS[@]}" run --rm seed; then
  echo "::error::the production config let the development seed run"
  exit 1
fi
echo "production config boots, takes a payment and refuses the seed"
