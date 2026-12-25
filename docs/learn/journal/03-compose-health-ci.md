# 03 (part 2). Compose health CI job

Thread: Mock acquirer and test merchant (wave 1), side task. Read
[`../concepts.md`](../concepts.md) concept "Container health check and `--wait`".

## 1. What was built

A CI job, `compose-health`, that really starts the Docker Compose stack (Postgres, Redis,
Kafka, Prometheus, Grafana, the mock acquirer and the test merchant), runs the one-shot jobs
(topic creation, migrations, seed) and fails unless every container is healthy and nothing has
crashed or restarted. The logic lives in `infra/check_compose_health.sh`, so anyone can run
the same check on their machine.

## 2. Why it was designed this way

- **Foundation only ran `docker compose config -q`.** That proves the file parses, not that
  the containers start. A wrong path or a bad health check passes it.
- **A script, not inline YAML**, so CI and a developer run the identical check.
- **Two layers.** `up --wait` blocks until health checks pass; a final loop then inspects
  every container for state, health and restart count, because a crashed or restarting
  container can slip past `--wait`.
- **One-shot jobs must exit 0.** `kafka-topics`, `migrate` and `seed` are not health-checked;
  their exit code is the check.
- **Logs on failure.** The script prints each container's last 80 log lines so the CI log
  explains the failure without a re-run.

## 3. Concepts used

Container health check and `--wait` (see `concepts.md`).

## 4. Code walkthrough

`infra/check_compose_health.sh`: create `.env` (`scripts/gen_env.py`), list services from
`docker compose config --services`, `up -d --build --wait`, run the three one-shot jobs,
print and judge every container's `State.Status/Health.Status/RestartCount`, dump logs and
exit 1 on any problem. `.github/workflows/ci.yml` job `compose-health` just runs it.

## 5. What went wrong and how it was fixed

Docker is not available where this was written, so the first real run is CI itself.
Findings from that run are listed here (see the bottom of this file).

## 6. Check it yourself

```
infra/check_compose_health.sh      # needs Docker; ends with "compose stack is healthy"
docker compose --env-file .env -f infra/docker-compose.yml down -v   # clean up
```

## 7. Interview questions

1. **What does a health check prove that "the process is running" does not?** That the service
   answers real requests, not only that it was launched.
2. **Why check exit codes of init containers?** They have no steady state to probe; success
   is "ran to completion with code 0".
3. **Why validate Compose in CI at all?** Local setup instructions rot silently; CI is the only
   thing that runs them from scratch on every change.
4. **`depends_on: service_healthy` vs `service_started`?** Started means the process exists;
   healthy means it is ready, which is what a dependent service needs.
5. **Why print logs on failure?** CI machines vanish; the log is the only evidence.

## Findings from the first real run

The first CI run passed: Postgres, Redis, Kafka, the mock acquirer and the test merchant all
reported `healthy`, and topic creation, migration and seed exited 0. So the Foundation compose
files had no bug that stopped them booting. The check did show that Prometheus and Grafana
had **no health check** (state `running/no-healthcheck`), meaning the job could not tell a
working one from a broken one. This PR adds `wget` health checks for both
(`/-/healthy` and `/api/health`).
