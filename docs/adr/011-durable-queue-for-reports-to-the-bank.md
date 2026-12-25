# ADR 011: Reports to the bank are queued in the database, in the same commit as the money

Status: accepted (Payments core thread)

## Context

After a capture, refund or void commits, the API tells the bank what moved, so that the bank's
settlement file matches our ledger. The first version made one best-effort call after the
commit. Three things could lose that call for good: the bank being down for longer than two
attempts, the circuit breaker being open, and the API crashing between the commit and the call.
Our ledger stayed right, but the reconciler would flag the payment every night, and "zero
mismatches after a load test" (spec stage 6) could not be promised.

## Options considered

1. **More retries inside the request.** Slower requests, and a crash still loses the report.
2. **Work out from the ledger what the bank is missing**, by comparing with the settlement file.
   That makes the reconciler write, which ADR 008 (reconciler) rules out, and it would hide the
   very mismatches it exists to report.
3. **Reuse the Kafka outbox.** Its rows are published to a topic merchants' webhooks are fed
   from. A bank report is not a merchant event, and the API would need a consumer to act on it.
4. **A small table, `payments.acquirer_reports`, written in the same transaction as the money
   change, and a background job that sends open rows.** The outbox idea with an HTTP call at
   the end instead of Kafka.

## Decision

Option 4.

- The primary key is the acquirer request id (`cap_<payment>`, `rep_<refund>`,
  `void_<payment>`). Every retry reuses it and the bank is idempotent on it, so sending twice
  is harmless and the job is free to be at-least-once.
- A row ends in exactly one of two ways: `delivered_at` (the bank accepted) or `rejected_at`
  (the bank answered 404, 409 or 422). A refusal is a decision, so it is not retried; it stays
  visible in the table and as a reconciler mismatch for a person to look at.
- There is no limit on attempts while the bank is unreachable. Giving up would bring back the
  problem this table solves.

## Consequences

- A migration (`0003`), one more insert per capture, refund or void, and one more background job.
- Rows are kept after delivery. They are a record of what the bank was told and when; the
  partial index on open rows keeps the job's query small.
- Captures made before this migration have no row. Nothing is deployed yet, so there is
  nothing to backfill.
