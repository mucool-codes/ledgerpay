# 09a. Making the payments API cheaper per request, and able to use more than one core

Thread: Proof. The load tests that found this are in journal 09 (the next pull request), with
the saved before and after numbers. This entry explains the changes and claims no numbers. The
decision is [ADR 014](../../adr/014-worker-processes-and-idle-connection-checks.md).

## 1. What was built

Four changes to the payments API: two pieces of wasted work removed from every request, a
database connection pool that stops opening and re-checking connections needlessly, and the
option to run several worker processes with correct metrics.

## 2. Why it was designed this way

- **The API is limited by one processor core.** A Python process runs one piece of Python at a time.
  When it is busy all the time, a faster database or a bigger machine changes nothing.
- **Remove waste first, then add processes.** Extra workers multiply waste too.
- **Trace sampling is not presented as a fix.** Recording fewer traces is also cheaper, but that
  is a trade, not an improvement. The load tests measure it separately.
- **The money path was left alone.** Fewer SQL statements per capture would save more, but it is
  the code where a mistake costs most.

## 3. Concepts used

[Connection pool](../concepts.md#connection-pool),
[Worker process and the GIL](../concepts.md#worker-process-and-the-gil),
[Lease](../concepts.md#lease-claim-with-an-expiry),
[Counter, gauge and histogram](../concepts.md#counter-gauge-and-histogram).

## 4. Code walkthrough

1. `libs/common/telemetry/tracing.py`, `tracer`: used to build a new tracer object for every span.
   It now keeps one until the tracing provider changes.
2. `pyproject.toml`, `sniffio`: the HTTP library tries to import this small package on every call
   to the bank. When it is missing, Python searches the disk each time. Installing it ends that.
3. `libs/common/db.py`: a fixed pool, and `_ping_idle_connections`, which checks a connection only
   if nobody used it for a second.
4. `infra/compose/payments-api.yml`: `WEB_CONCURRENCY` and the trace sampling ratio can now be set
   from the shell. The defaults are the old behaviour.
5. `libs/common/telemetry/metrics.py`, `render_metrics`: adds up the numbers of all workers.
   Without it, each scrape would show the counts of whichever worker happened to answer.

## 5. What went wrong and how it was fixed

- **My first two explanations were wrong.** I blamed trace logging, then the connection check. I
  turned each off alone and the API still stopped at about the same load. Only measuring its
  processor time, and then sampling where that time went, showed many small costs and no single
  large one. Lesson: measure what is full before guessing why.
- **Adding workers without changing metrics would have broken the dashboard silently.** Counters
  would have jumped up and down as different workers answered. The new unit test starts two real
  processes and checks that their counts are added.

## 6. Check it yourself

```bash
.venv/bin/pytest tests/unit/test_workers.py tests/unit/test_telemetry.py
.venv/bin/pytest tests/integration/test_db_pool.py tests/integration/payments_api/test_acquirer_timeout.py
# The whole stack with two workers, including the dashboard and trace checks:
WEB_CONCURRENCY=2 infra/check_compose_health.sh && WEB_CONCURRENCY=2 infra/check_observability.sh
```

Expect every test to pass and the last command to print lines starting with `ok:`.

## 7. Interview questions

1. **How did you know the API was limited by processor time and not by the database?** Its
   container used about one full core while PostgreSQL's connections sat idle, waiting for it.
2. **Why do more workers help a Python service?** One process runs one thread of Python at a time.
   Separate processes can each use a core.
3. **What breaks when you go from one process to several?** Anything kept in memory: metrics, the
   circuit breaker, background jobs. Each had to be shared, accepted or shown to be safe.
4. **Why not check every database connection before using it?** It adds round trips to every
   transaction. Checking only idle ones keeps nearly all the safety.
5. **What happens if a connection breaks while in use?** That request fails, the pool is emptied,
   and the client's retry with the same idempotency key is safe.
