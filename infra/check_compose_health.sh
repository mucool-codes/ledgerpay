#!/usr/bin/env bash
# Boot the local Compose stack and fail unless it really comes up.
#
# Steps: start long-running services and wait for their health checks, run the one-shot jobs
# (topic creation, migrations, seed) and require exit code 0, then print a table of every
# container's state. On any failure the logs of the broken containers are printed so the CI
# log says why. Used by the `compose-health` CI job and runnable by hand: infra/check_compose_health.sh
set -uo pipefail
cd "$(dirname "$0")/.."

python3 scripts/gen_env.py >/dev/null
COMPOSE=(docker compose --env-file .env -f infra/docker-compose.yml)
fail=0

dump_logs() {
  echo "::group::container logs"
  "${COMPOSE[@]}" ps -a
  "${COMPOSE[@]}" logs --no-color --tail=80
  echo "::endgroup::"
}

# Everything that has a health check. `--wait` blocks until each is healthy or one fails.
SERVICES=$("${COMPOSE[@]}" config --services | grep -vE '^(migrate|seed|kafka-topics)$' | tr '\n' ' ')
echo "long-running services: $SERVICES"
if ! "${COMPOSE[@]}" up -d --build --wait --wait-timeout 240 $SERVICES; then
  echo "::error::services did not become healthy"
  dump_logs
  exit 1
fi

for job in kafka-topics migrate seed; do
  if ! "${COMPOSE[@]}" run --rm "$job"; then
    echo "::error::one-shot job '$job' failed"
    fail=1
  fi
done

# Final check, independent of --wait: no container may be unhealthy, restarting or crashed.
echo "---- container states ----"
while read -r id; do
  name=$(docker inspect -f '{{.Name}}' "$id")
  state=$(docker inspect -f '{{.State.Status}}/{{if .State.Health}}{{.State.Health.Status}}{{else}}no-healthcheck{{end}}/{{.RestartCount}}' "$id")
  echo "$name $state"
  case "$state" in
    running/healthy/0 | running/no-healthcheck/0) ;;
    *) echo "::error::$name is $state"; fail=1 ;;
  esac
done < <("${COMPOSE[@]}" ps -q)

# Healthy containers can still be wired together wrongly, so send real payments through.
if [ "$fail" -eq 0 ] && ! python3 scripts/check_webhook_delivery.py; then
  echo "::error::webhooks for the seeded merchants were not delivered"
  fail=1
fi

if [ "$fail" -ne 0 ]; then dump_logs; exit 1; fi
echo "compose stack is healthy"
