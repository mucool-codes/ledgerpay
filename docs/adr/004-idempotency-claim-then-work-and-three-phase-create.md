# ADR 004: Idempotency claim in its own transaction, and create in three phases

Status: accepted (Payments core thread)

## Context

The idempotency contract needs two things that pull in opposite directions. The claim ("this
key is in progress") must be visible to other requests immediately, so they get 409 instead of
doing the work again. The work and its "completed" mark must commit together, so a crash
leaves nothing half done. Creating a payment also calls the bank over HTTP, which must not
happen inside a database transaction (it would hold locks while waiting on a network call).

## Options considered

- **One transaction for everything, bank call inside.** Simple, but a crash after the bank
  approved and before our commit loses the authorization: the bank holds an approval we know
  nothing about. Also holds connections and locks during the call.
- **Claim in its own transaction, work in a second one.** Fine for capture, void, refund and
  admin calls (no network call).
- **For create: claim, then three phases.** Chosen.

## Decision

`Idempotency.claim` is one short transaction: `INSERT ... ON CONFLICT DO NOTHING`. Exactly one
concurrent request wins the insert; the others read the row and answer 409 (in progress),
replay (completed) or 422 (different request). A key whose lock expired is taken over with a
conditional `UPDATE`, which only one taker can win.

Operations without a network call (`Idempotency.run`) do the work and mark the key completed
in **one** transaction. If the work raises, it rolls back and the key is deleted, so the client
can retry the same key.

Create runs three phases:
1. One transaction: insert the payment as `created`, its audit and outbox rows, and a resume
   marker (`{"payment_id": ...}`) in the idempotency row.
2. Ask the bank, outside any transaction. The acquirer request id is the payment id, so asking
   twice cannot authorize twice.
3. One transaction: lock the payment, apply the bank's answer, and mark the key completed.

If the process dies between 1 and 3, the key stays locked until `locked_until`; a retry then
takes it over, reads the marker, and finishes the same payment instead of creating a second.
If the bank never answers, the payment stays `created` (reason `acquirer_timeout`) and the
resolver job (`services/resolver.py`) asks the bank for the result later.

Responses that contain secrets (new API keys, webhook secrets) are stored encrypted in
`idempotency_keys.response_body`, so a replay returns the same secret without keeping it in
plaintext.

## Consequences

- A create whose bank call fails still returns 201 with status `created`; its stored response
  keeps saying `created` on replay. `GET /v1/payments/{id}` shows the current state.
- Admin calls need an idempotency scope, but the table is keyed by merchant. They use one
  reserved suspended merchant (`mer_PLATFORM...`) created at startup.
- Known limit: a payment the bank never decides stays `created`; there is no automatic expiry
  yet. The reconciler thread should report such payments.
