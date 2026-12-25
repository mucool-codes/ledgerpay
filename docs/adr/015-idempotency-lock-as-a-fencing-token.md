# ADR 015: The idempotency lock is a fencing token, and a full server says so at the door

Status: accepted (Proof thread). Extends ADR 004.

## Context

An idempotency key is locked for 30 seconds. After that, a retry may take it over, because the
first owner has probably crashed (ADR 004). The retry storm (journal 09b) showed the case that was
missed: the owner was alive, but had waited more than 30 seconds for a database connection. Then
both did the work under one key. For a create that meant two payments. For a partial refund it
would have meant refunding twice.

## Options considered

1. **A longer lock.** Makes it rarer, not impossible, and a client waits longer after a real crash.
2. **Hold a database lock for the whole request.** It would be held during the call to the bank, which
   ADR 004 rules out.
3. **A fencing token.** Every claim gets a new value, and an owner may only write while its value is
   still the current one.

## Decision

Option 3. The token is the existing `locked_until` value: every claim sets a new one, so no
migration is needed. Saving the resume marker, completing the key and releasing it all require
`locked_until` to equal the token.

- The marker and the completion are written in the same transaction as the money change. If the token
  is old, that whole transaction rolls back and the client gets 409 `idempotency_in_progress`.
- Releasing with an old token does nothing, so a late failure cannot free the new owner's key.
- A key that already points to a saved payment is never released. If a commit works but its confirmation
  is lost, the request thinks that it failed; freeing the key then would let a retry make a second payment.

This covers all seven writes that take a key, because six share `Idempotency.run` and the seventh,
creating a payment, uses the same functions. `test_lost_lock.py` goes through each of them.

Two limits keep an overloaded server out of that situation in the first place:

- A request waits at most 5 seconds for a database connection, then gets 503 `service_busy` with
  `Retry-After`. Before, it waited 30 seconds, as long as the lock, and then got a 500.
- One process works on at most 100 requests at once (`LEDGERPAY_MAX_REQUESTS_IN_FLIGHT`). More are turned
  away at the door with the same 503. With only the first limit the storm was correct but slow: every
  request did a little work, gave up and started again. Health checks are always let in, because a busy
  server must not be restarted.

## Can a lost key leave an authorization behind at the bank?

No. There are two cases, and each has a test:

- The key is lost before the payment is saved: that save is rolled back, and the bank is only called
  after it. The bank never hears of it.
- The key is lost during or after the bank call: the retry finds the marker and carries on with the same
  payment, whose id is also the bank's request id. The bank answers both with the same authorization.

What can still happen is not caused by a lost key: a client that never comes back leaves an
authorized payment that nobody captures or voids. Nothing expires it automatically (a limit ADR 004
names too). A client that repeats a payment with a *new* key makes a new payment; that is what a key
means.

## Consequences

- A slow owner may do its work for nothing. It is never applied twice.
- Correctness no longer depends on how long a request takes. The two limits only make lost locks rare
  and let a full server finish work.
- Requests turned away are counted in `/metrics` under the route `(turned away)`.
- The limit is per process and fixed. If the bank is slow, 100 waiting requests fill it, and others are
  refused until the circuit breaker opens.
- Clients must treat 503 like 409: wait, then repeat with the same key.
