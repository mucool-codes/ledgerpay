# ADR 006: Redis fails open, and the circuit breaker lives in each process

Status: accepted (stage 4)

## Context

Stage 4 puts three things on the request path: a Redis rate limiter, a Redis cache of API-key
lookups, and a circuit breaker around the acquirer. Each can fail, and each failure needs a
decision made in advance, not during an outage.

## Decisions

**1. If Redis is unreachable, the limiter fails open and the cache is skipped.**
Redis here is an optimisation and a safety valve, not the source of truth: PostgreSQL still
authenticates every request. The alternative, failing closed (reject everything when Redis is
down), turns a cache outage into a full payments outage. We accept a short period without rate
limits instead, log `rate_limiter_unavailable` every time, and expose Redis in `/readyz`.
Redis calls have a 250 ms timeout so a hung Redis cannot slow requests either.
Trade-off: during that window a leaked key is not throttled. Documented in `docs/security.md`.

**2. The token bucket is one Lua script that uses Redis's own clock (`TIME`).**
A read-then-write from Python would let two requests both see "one token left". A script runs
as one uninterrupted step inside Redis. Using Redis time rather than the caller's means API
instances with drifting clocks cannot disagree about when tokens refill.

**3. Only successful key lookups are cached, for 60 seconds, and revoke deletes the entry.**
Caching "not found" would let an attacker fill Redis with junk and would make a brand new key
fail for up to a minute. The cache is keyed by key hash, not by the key.
Known gap: a request that read the old row from PostgreSQL just before the revoke commits can
write the entry back after the revoke deletes it. It then lives at most 60 seconds. We accept
that over adding a version counter; the revoke response says when Redis could not be cleared.

**4. The circuit breaker state is per process and in memory.**
Sharing breaker state through Redis would make the breaker depend on the thing it should not
depend on during an incident, and one extra network call on every payment. Each instance learns
the bank is down after 20 of its own calls. With the single-host deployment (ADR 002) there is
one API process, so the cost of this choice is zero today.
The breaker counts only `AcquirerUnavailable` (timeouts, connection errors, 5xx). A decline is
a healthy bank answering "no".

**5. An open breaker rejects new payments before creating them (503), instead of leaving them in
`created` for the resolver.** The resolver design (ADR 004) is for when we do not know what the
bank decided. With the circuit open we know the bank was not asked, so telling the client at
once, with `Retry-After`, is clearer than a payment stuck in `created`.

## Consequences

- Redis can be restarted without an outage; the API only briefly loses limits and cache.
- Rate limits are exact across any number of API instances. Breaker state is not shared.
- New acquirer methods must be added to `GuardedAcquirer` to be protected by the breaker.
