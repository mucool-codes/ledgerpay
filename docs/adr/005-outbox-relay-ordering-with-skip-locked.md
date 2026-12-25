# ADR 005: Relay ordering: `SKIP LOCKED` plus "no earlier unpublished row"

Status: accepted (Events thread)

## Context

The spec asks the relay to read unpublished rows with `SELECT ... FOR UPDATE SKIP LOCKED` so
several relays can run at once, and also asks for events of one payment to be published in
order. These two collide. If relay A holds a payment's first row, relay B skips it (that is
what `SKIP LOCKED` does) and happily takes the payment's *second* row, which can reach Kafka
first.

A test showed it, not a thought experiment: with two relays and the plain query, the order
check failed on the first run (see journal 04, "What went wrong").

## Options considered

1. **One relay only.** Simple, but a single point of failure and no horizontal scale.
2. **Advisory lock per payment** (`pg_try_advisory_xact_lock(hashtext(aggregate_id))`).
   Correct, but a second locking mechanism next to the row locks, with hash collisions.
3. **`SKIP LOCKED` plus a `NOT EXISTS` filter**: a row is eligible only if no earlier row
   (lower `seq`) of the same payment is still unpublished.

## Decision

Option 3. A row locked by another relay still has `published_at IS NULL`, because that
column only changes when its transaction commits. So it keeps blocking its successors until
it is really published. Only the Kafka key (payment id) and the `seq` order matter.

## Consequences

- A batch contains **at most one row per payment**. A payment with four events needs four
  batches. Batches are fast and the relay loops straight away when a batch was full, so this
  costs latency in tens of milliseconds, not correctness. If it ever became a bottleneck, the
  fix is to let one relay take a payment's whole run of rows, not to drop the filter.
- Different payments still flow through different relays in parallel.
- A crash after publishing but before commit re-publishes the batch. Duplicates are
  expected; consumers de-duplicate on `event_id` (ADR 006).
- A row that fails schema validation is logged and left unpublished (it also blocks that
  payment's later events). A silent drop of a money event would be worse. An alert on
  "oldest unpublished row age" (observability thread) will surface it.
- Producer settings: `acks=all`, idempotent producer. `published_at` is set only after every
  message in the batch is acknowledged.
