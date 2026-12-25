#!/usr/bin/env bash
# How much processor time the production setup uses while nobody sends payments. That decides
# whether a small server is big enough, and what it costs if it bills by processor credits.
# Boots the production Compose config here the way infra/check_prod_stack.sh does, lets it settle,
# measures for a minute, saves docs/results/idle-production.json and removes everything it made.
#
#   make down && load/idle_production.sh        (STACK_BUILD=0 reuses the image ledgerpay:prodcheck)
set -euo pipefail
cd "$(dirname "$0")/.."

export COMPOSE_PROJECT_NAME=ledgerpay-prodcheck LEDGERPAY_IMAGE=ledgerpay:prodcheck AWS_REGION=none
export LEDGERPAY_DATABASE_URL=postgresql+asyncpg://ledgerpay:ledgerpay@postgres:5432/ledgerpay
LEDGERPAY_ADMIN_API_KEY=$(python3 -c 'import secrets; print(secrets.token_hex(20))')
LEDGERPAY_SECRETS_KEY=$(python3 -c 'import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())')
export LEDGERPAY_ADMIN_API_KEY LEDGERPAY_SECRETS_KEY
ARGS=(--env-file /dev/null -f infra/docker-compose.yml -f infra/docker-compose.prod.yml -f infra/docker-compose.prod-ci.yml)
trap 'docker compose "${ARGS[@]}" down -v --remove-orphans >/dev/null 2>&1' EXIT

[ "${STACK_BUILD:-1}" = 0 ] || docker build -q -t "$LEDGERPAY_IMAGE" .
docker compose "${ARGS[@]}" up -d --wait postgres
bash infra/scripts/start_stack.sh "${ARGS[@]}"

echo "settling for ${SETTLE:-120}s, so the quick start-up health checks are over"
sleep "${SETTLE:-120}"
.venv/bin/python -m load.run idle --name idle-production \
  --note "Production Compose config with no traffic. PostgreSQL runs here too; on AWS it is a separate RDS server, so leave it out when sizing the server."
