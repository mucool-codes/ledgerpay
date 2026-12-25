# ADR 014: API worker processes, and checking only idle database connections

Status: accepted (Proof thread)

## Context

Load tests showed that the payments API is the first thing to run out: one Python process uses
one processor core and no more, whatever the machine has. Part of its time went on work that
helps nobody (see journal 09a).

## Options considered

1. **Several uvicorn worker processes in one container** (`WEB_CONCURRENCY`). No new container,
   port or load balancer. Each worker has its own memory.
2. **Several API containers behind a load balancer.** The usual answer for many machines, but it
   needs a component the spec does not list.
3. **Rewrite the SQL to use fewer statements.** Saves the most per request, but touches the money
   path, which is the riskiest code to change for speed.

For dead connections: keep `pool_pre_ping` (three extra round trips on every checkout), check
nothing, or check only a connection that has been idle.

## Decision

- Worker count comes from `WEB_CONCURRENCY`. The default was 1 until the load tests (journal 09)
  showed that 2 is better; now it is 2, which is also the number of processors in production. `/metrics` adds up all workers through
  prometheus_client's multiprocess files, kept in memory.
- The pool has a fixed size (`LEDGERPAY_DB_POOL_SIZE`, default 10 per process, no overflow).
- A connection is checked before use only if it was idle for more than one second.

## Consequences

- Each worker runs its own copy of the background jobs. That is safe: the resolver re-checks the
  payment under a row lock, and the report job claims rows with `SKIP LOCKED`. Both have a test.
- The circuit breaker is per process (ADR 007), so each worker learns about a dead bank by itself.
- If the database drops a connection that was in use within the last second, one request can fail
  with a 500. The client retries with the same idempotency key and nothing is charged twice.
- Total connections are (workers + 3) x pool size. A unit test keeps that under what the
  production database allows.
- The Python process and garbage-collector metrics are not available in multiprocess mode. No
  dashboard panel used them.
