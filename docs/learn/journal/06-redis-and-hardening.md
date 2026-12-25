# 06. Redis and hardening: rate limits, cache, circuit breaker, SSRF guard

Thread: Redis and hardening (wave 2, stage 4). Read [`../concepts.md`](../concepts.md#redis-and-hardening-stage-4)
alongside, and [`../../security.md`](../../security.md) for the threat model.
Every claim below is backed by a test named in section 6. This entry contains no performance
numbers on purpose: load results come later from committed k6 scripts and saved result files.

## 1. What was built

Before this stage the API already had one error shape, request ids, hashed API keys and
encrypted webhook secrets (journal 02). Stage 4 added what a real gateway needs to survive
misuse and outages:

1. **Rate limiting per API key**, kept in Redis. Over the limit you get HTTP 429 and a
   `Retry-After` header. The default is 100 requests per second with a burst of 200; a
   merchant can have its own numbers (columns on the `merchants` table).
2. **A Redis cache of API-key lookups** for 60 seconds, so most requests skip a database query
   just to find out who is calling. Payment reads are never cached.
3. **A revoke endpoint** (`POST /v1/merchants/{id}/api_keys/{key_id}/revoke`, admin only) that
   makes the very next request with that key fail, even though the key was cached.
4. **A circuit breaker around the bank (acquirer)**: when half of the last 20 calls failed, stop
   calling it for 30 seconds. New payments then get `503 acquirer_unavailable` at once.
5. **An SSRF guard** (`libs/common/netguard.py`) that refuses webhook URLs pointing at private
   or internal addresses, checked when a merchant registers and, in the Events thread's
   follow-up, again before every send.
6. **Graceful shutdown**: on SIGTERM the server finishes in-flight requests (up to 25 seconds in
   Compose), then closes Redis, the bank client and the database pool.
7. **A log-secrecy test** that runs a whole session and searches the captured logs for every
   secret it used, and **`docs/security.md`**, the threat model.

## 2. Why it was designed this way

**Why a token bucket?** Imagine a bucket holding up to 200 tokens that is refilled at 100 per
second. Each request takes one token. A quiet client can burst 200 requests at once, then is held
to 100 per second. That matches how real clients behave (spiky) better than "at most 100 in any
calendar second", which lets someone send 200 around a second boundary.

**Why a Lua script?** The bucket update is "read tokens, add refill, take one, write back". If
that were four separate Redis calls from Python, two requests could both read "1 token left" and
both succeed. Redis runs a Lua script as a single uninterrupted step, so the sequence is atomic.
The script also asks Redis for the time (`TIME`) instead of trusting the caller's clock, so two
API servers with different clocks still agree.

**Why does the limiter fail open?** If Redis is down, the choice is between "no rate limits for
a while" and "every request rejected". Payments matter more than throttling, and PostgreSQL still
checks every key, so we keep serving and log it. This is [ADR 006](../../adr/006-redis-fails-open-and-breaker-is-per-process.md).

**Why cache only successful lookups?** If wrong keys were cached, an attacker could fill Redis
with garbage, and a key created a moment after someone tried it would stay "invalid" for a
minute. The cache key is the *hash* of the API key, so a Redis dump contains no usable key.

**Why revoke by deleting the cache entry, not waiting 60 seconds?** A leaked key must stop
working now. The revoke request first marks the row revoked in PostgreSQL and commits, then
deletes the Redis entry; the next request misses the cache, reads the revoked row and gets 401.

**Why a circuit breaker?** A dead bank means every payment call waits for a timeout (3 seconds,
twice). With enough traffic all workers end up waiting on a bank that cannot answer, and the API
stops serving even requests that do not need the bank. The breaker notices and fails fast
instead, then lets one probe call through after 30 seconds to see if the bank is back.

**Why does an open breaker return 503 instead of creating a payment in `created`?** The resolver
(journal 02) exists for "we asked the bank and do not know the answer". With the circuit open we
know we did not ask, so an honest immediate error with `Retry-After` is better than a payment
that sits unresolved.

**Why check the webhook URL twice?** Registration gives the merchant fast feedback. But DNS can
change afterwards (`hooks.example.com` is public today and points at `10.0.0.5` tomorrow), so
the check must also run at send time. See the threat model for the gap that remains.

## 3. Concepts used

Token bucket, atomic Lua script in Redis, cache-aside with explicit invalidation, fail open
versus fail closed, circuit breaker (closed, open, half-open), SSRF and DNS rebinding,
graceful shutdown, log redaction. All defined in [`../concepts.md`](../concepts.md#redis-and-hardening-stage-4).

## 4. Code walkthrough

| File | What it does |
| --- | --- |
| `services/payments_api/ratelimit.py` | The Lua token bucket and `RateLimiter.take()`. |
| `services/payments_api/authcache.py` | `AuthCache`: get, put with 60 s TTL, invalidate. Every Redis error is caught and logged, so a Redis failure means a database read, never a failed request. |
| `services/payments_api/auth.py` | `authenticate_merchant` asks the cache first, then PostgreSQL (`_load_key`), and caches only a hit. |
| `services/payments_api/deps.py` | `current_merchant` authenticates, then `enforce_rate_limit` takes a token or raises 429. `acquirer_available` is the 503 check on `POST /v1/payments`. |
| `services/payments_api/resilience.py` | `CircuitBreaker` (a rolling window of the last 20 results, with an injectable clock for tests) and `GuardedAcquirer`, which sends every bank call through the breaker. |
| `services/payments_api/redis_client.py` | One factory for the Redis client: 250 ms timeouts and a *blocking* pool (waits briefly for a free connection instead of erroring when busy). |
| `services/payments_api/services/merchants.py` | `revoke_api_key`; webhook URL check at registration. |
| `libs/common/netguard.py` | `check_webhook_url`: resolve the host, reject any non-public address. |
| `services/payments_api/main.py` | Builds Redis and the breaker for the real process; the lifespan closes resources on shutdown. |
| `infra/compose/payments-api.yml` | `--timeout-graceful-shutdown 25`, and the explicit local-only `LEDGERPAY_ALLOW_PRIVATE_WEBHOOK_URLS=true`. |

Order of a request: request id (middleware) -> authenticate (cache, else database) -> rate limit
-> open-circuit check (payment create only) -> the payment code from journal 02.

## 5. What went wrong and how it was fixed

1. **The first concurrency test failed with "Too many connections" from Redis.** The default
   Redis connection pool refuses callers beyond its size. 500 concurrent limiter calls hit that.
   Worse, our own code treats a Redis error as "limiter down, fail open", so in production the
   limiter would have silently stopped limiting at exactly the moment of highest traffic. The fix
   is `redis_client.py`: a blocking pool of 100 connections where a caller waits up to 250 ms for
   a free one. Lesson: a fail-open path hides bugs, so test it under load, not just with Redis stopped.
2. **A test merchant URL that does not resolve broke an existing test.** `merchant.example` is
   reserved and has no DNS, so a strict "must resolve" rule at registration rejected a harmless
   URL. A merchant may also register a URL before its DNS exists. Registration therefore accepts
   hosts that do not resolve yet but still checks any that do; the send-time check requires
   resolution (an unresolvable host is just a failed delivery).
3. **Ruff flagged the Lua script as a "hardcoded password"** because the constant was called
   `_TOKEN_BUCKET`. A lint false positive; renamed rather than silenced.
4. **A known gap we chose to accept:** a request that read the old key row just before a revoke
   commits can re-insert the cache entry after the revoke deletes it. It then lives at most 60
   seconds. Closing it needs a version counter in the cache; written up in ADR 006.

## 6. Check it yourself

Needs Docker (Testcontainers starts PostgreSQL and Redis), or set `TEST_DATABASE_URL` and
`TEST_REDIS_URL` to existing ones.

```bash
make install
.venv/bin/pytest tests/unit/test_circuit_breaker.py tests/unit/test_netguard.py -v
.venv/bin/pytest tests/integration/payments_api/test_hardening.py tests/integration/payments_api/test_log_secrecy.py -v
```

| Claim | Test |
| --- | --- |
| The limit is exact under concurrency | `test_limiter_is_exact_under_concurrency` (500 simultaneous calls, burst 50, exactly 50 allowed) |
| 429 has `Retry-After` and the standard error body | `test_over_limit_gets_429_with_retry_after_and_the_standard_error_shape` |
| Each merchant can have its own limit | `test_each_merchant_has_its_own_limit` |
| A dead Redis does not stop the API | `test_a_dead_redis_does_not_take_the_api_down` |
| Lookups are cached; revoke works on the next request | `test_lookup_is_cached_and_revoke_takes_effect_on_the_next_request` |
| Wrong keys are never cached | `test_wrong_keys_are_never_cached_and_unknown_key_revoke_is_404` |
| Breaker opens, fails fast, probes, recovers | `tests/unit/test_circuit_breaker.py` |
| An open breaker returns 503 and the bank is not called | `test_open_breaker_fails_fast_with_503_and_the_bank_is_not_called` |
| Internal addresses are refused | `tests/unit/test_netguard.py`, `test_private_webhook_urls_are_rejected_at_registration` |
| In-flight request survives shutdown | `test_sigterm_style_shutdown_finishes_the_in_flight_request` |
| No secret in logs | `test_no_secret_reaches_the_logs` |

Try it by hand with the Compose stack: create a merchant with
`"webhook_url": "http://169.254.169.254/"` and read the 422.

## 7. Interview questions

1. **How do you rate limit across several API servers, exactly?** One shared Redis bucket per key,
   updated by a Lua script so read-modify-write is atomic, using Redis's clock.
2. **What happens to your API when Redis dies?** The limiter fails open and lookups fall back to
   PostgreSQL; payments keep working, unthrottled, and it is logged. Chosen deliberately (ADR 006).
3. **A merchant's key leaks. How fast can you stop it?** Revoke deletes the cached entry after
   committing the revoke, so the next request is rejected. Worst case when Redis is unreachable:
   the 60-second TTL.
4. **Explain closed, open and half-open.** Closed: calls pass and results are counted. Open:
   calls fail immediately for 30 seconds. Half-open: one probe is allowed; success closes the
   breaker, failure re-opens it.
5. **What is SSRF and why is a one-time URL check not enough?** Making our server fetch an
   internal URL for an attacker. DNS can change after registration (rebinding) and redirects can
   point inside, so check again at send time, do not follow redirects, and ideally connect to the
   address you validated.
