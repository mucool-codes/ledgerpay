# Security and threat model

A short, honest list of what could go wrong, what Ledgerpay does about it, which test proves
it, and what is left over. "Left over" matters: a threat model that lists no gaps is not one.

Scope: the payments API, its Redis, the webhook path to merchants. Out of scope: card data
(the mock acquirer takes none), TLS termination (a real deployment puts a load balancer with TLS in
front, see ADR 002), and AWS account security.

## What is protected, and where secrets live

| Secret | Stored as | Shown | Never appears in |
| --- | --- | --- | --- |
| Merchant API key (`lp_test_...`) | SHA-256 hash only (`api_keys.key_hash`) | once, at creation | logs, database, Redis |
| Merchant webhook secret (`whsec_...`) | Fernet-encrypted (`webhook_secret_encrypted`) | once, at creation | logs, idempotency table (stored sealed) |
| Admin key | environment variable / SSM parameter | never | logs |
| Secrets key (Fernet) | environment variable / SSM parameter | never | logs, repo (`.env` is git-ignored; CI scans for secrets) |

The Redis auth cache is keyed by the key's **hash** (`lp:auth:<sha256>`), so even a full dump
of Redis does not contain a usable API key.

## Threats

### 1. An API key leaks

*Scenario:* a merchant commits their key to a public repository, or a log aggregator stores it.

*What we do:*
- Keys are stored hashed, so a database leak does not leak keys (an attacker gets hashes of
  192-bit random tokens, which cannot be reversed or guessed).
- `POST /v1/merchants/{id}/api_keys/{key_id}/revoke` (admin) revokes a key. The cache entry is
  deleted in the same request, so the next request with that key gets 401.
  Test: `test_lookup_is_cached_and_revoke_takes_effect_on_the_next_request`.
- A leaked key is rate limited like any other (default 100 requests per second, burst 200),
  which bounds how fast it can be abused before someone notices.
- Logs redact secret-looking fields, and a test greps a whole captured session for every secret
  it touched. Test: `test_no_secret_reaches_the_logs`.

*Left over:* a key is all-or-nothing (no scopes), and nothing alerts the merchant that a key
is being used from a new place. A revoke while Redis is unreachable returns
`cache_invalidated: false`; a cached copy can then serve for up to 60 seconds once Redis is back
(the entry's own TTL bounds it).

### 2. A webhook is replayed

*Scenario:* someone captures a signed `payment.captured` request and sends it again to the
merchant, hoping to ship goods twice.

*What we do:*
- Every webhook carries `Ledgerpay-Signature: t=<unix>,v1=<HMAC-SHA256 of "t.body">`. The
  timestamp is inside the signed text, so it cannot be changed. The reference merchant server
  rejects signatures older than 5 minutes. Tests: `tests/unit/test_signing.py`.
- Every event has a stable event id. Merchants must treat a repeated id as already handled
  (the test merchant does, and counts duplicates). Our own retries re-send the same id, so
  "at least once" delivery is safe only because the receiver is idempotent.

*Left over:* inside the 5-minute window an identical replay still has a valid signature. Only the
event id stops it, and that is the merchant's job. We cannot enforce it for them.

### 3. A request is submitted twice (double submit)

*Scenario:* a customer double-clicks "pay", or a client retries after a timeout.

*What we do:* every money-moving call requires an `Idempotency-Key`. Same key and same body
returns the stored response and never repeats the work; same key with a different body is a 422.
Create, capture, refund and void are all covered; create has a test that fires 1,000 identical
requests and expects one payment.
See ADR 004 and journal 02. Rate limiting is a separate control and does not replace this.

*Left over:* keys are kept 24 hours; a retry after that is a new request.

### 4. SSRF through webhook URLs

*Scenario:* a merchant registers `http://169.254.169.254/latest/meta-data/` (the cloud metadata
service) or `http://10.0.0.5:5432/` as their webhook URL. Our dispatcher sits inside our
network, so it would make that request for them and could leak credentials or probe internal
services.

*What we do:* `libs/common/netguard.py` resolves the host and refuses the URL if **any** address
it resolves to is not a public internet address: private ranges (10/8, 172.16/12, 192.168/16),
loopback, link-local (including 169.254.169.254), carrier-grade NAT (100.64/10), multicast,
reserved, and IPv4 addresses hidden inside IPv6 (`::ffff:10.0.0.1`, NAT64). Odd spellings such
as `http://2130706433/` (an integer for 127.0.0.1) are resolved by the operating system first,
so they are caught too. Userinfo (`user:pass@`) and non-http(s) schemes are refused.

The check is meant to run twice (the second part is **not in place yet**, see below):
1. **At registration** (`POST /v1/merchants`): the merchant gets a 422 `invalid_webhook_url`.
   A host that does not resolve yet is allowed through, because DNS may not exist yet.
2. **Right before every send**, in `services/webhook_dispatcher`. **Status: missing.** The
   dispatcher does not call the guard yet; the Events thread adds it in a small follow-up PR
   after this one merges. Until then a merchant whose hostname changes after registration is
   not caught. It is needed because DNS can change after
   registration (a hostname that was public when registered can later point inside our
   network: "DNS rebinding"). The dispatcher must also never follow redirects, since a public
   URL can answer `302 -> http://169.254.169.254/`.

The local exception: Compose's test merchant lives on a private address, so
`LEDGERPAY_ALLOW_PRIVATE_WEBHOOK_URLS=true` is set **only** in `infra/compose/payments-api.yml`.
The default is false and the Terraform/EC2 deployment must not set it.

*Tests:* `tests/unit/test_netguard.py` (every address class), `test_private_webhook_urls_are_
rejected_at_registration`, `test_private_url_exception_is_explicit`.

*Left over:* the check and the connection are two separate DNS lookups, so a hostile DNS server
can still answer differently the second time (a small time-of-check/time-of-use gap). The full
fix is to connect to the exact IP that was validated; the dispatcher can do that by passing the
returned address list to its HTTP client. An egress firewall rule on the EC2 security group that
blocks private ranges would close it for good (not in place yet).

### 5. Abuse and overload

- **One key floods the API:** token-bucket limit per API key in Redis, one atomic Lua script, so
  the limit is exact however many API instances run. Over the limit: `429` with `Retry-After`.
  Test: `test_limiter_is_exact_under_concurrency`.
- **The bank is down:** the circuit breaker stops calling it after half of the last 20 calls
  failed, for 30 seconds, so our workers are not tied up waiting on timeouts. New payments get
  `503 acquirer_unavailable` with `Retry-After`. Test: `test_open_breaker_fails_fast_with_503_...`.
- **Redis is down:** the limiter **fails open** and lookups fall back to PostgreSQL (see
  ADR 007). The API stays up but is briefly unprotected by rate limits. We chose availability
  of payments over strict limiting, and log `rate_limiter_unavailable` so it is visible.

*Left over:* unauthenticated requests (bad keys) are not rate limited per key, since there is no
key to count against; a per-IP limit at the load balancer would cover that. Admin routes have no
rate limit; the spec says they are never exposed on the public load balancer path.

### 6. Admin key compromise

The admin key can create merchants and keys. It is compared in constant time, lives only in
the environment (SSM Parameter Store in AWS), and admin routes must not be exposed on the public
load balancer path. *Left over:* one shared admin key, no per-person audit trail.

## What is tested, in one place

| Control | Test file |
| --- | --- |
| Rate limit exact and per key, 429 shape | `tests/integration/payments_api/test_hardening.py` |
| Cache, revoke, no negative caching | same |
| Circuit breaker states | `tests/unit/test_circuit_breaker.py`, same integration file |
| SSRF address classes | `tests/unit/test_netguard.py` |
| No secrets in logs | `tests/integration/payments_api/test_log_secrecy.py` |
| Graceful shutdown finishes in-flight requests | `test_hardening.py` |
