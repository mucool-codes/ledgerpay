# 07a. Trace context in the outbox row (a small PR before observability)

Thread: Observability (wave 2, spec stage 5, first half). Read [`../concepts.md`](../concepts.md)
alongside, and [ADR 009](../../adr/009-trace-context-travels-in-the-outbox-row.md). This is
entry 07a; the metrics, traces and dashboard land in entry 07, which builds on this one.

## 1. What was built

One new nullable column, `payments.outbox.traceparent`, and the plumbing to carry it:
the API will store the trace context there (that hook is in entry 07), the relay copies it
into the Kafka envelope (`EventEnvelope.traceparent`, optional), and the dispatcher keeps it
out of the signed body it sends to merchants. Nothing changes for a caller yet: the column is
always `NULL` until the tracing code arrives.

## 2. Why it was designed this way

A trace is a tree of timed steps that share one trace id. Within one process the id lives in
memory. Here the work is handed from the API to the relay to the dispatcher through a
database row and a Kafka topic, possibly hours apart, so the id has to be written down with
the work. The standard way to write it down is the W3C `traceparent` string
(`00-<trace id>-<parent span id>-<flags>`). ADR 009 compares three homes for it (Kafka
header, inside `payload`, new column plus envelope field) and explains why the column won.

Why a separate small PR: it changes a migration and a shared schema (`libs/events`), which
other threads build on. Landing it alone keeps that change reviewable, and it needs no
tracing library.

## 3. Concepts used

[Trace context propagation](../concepts.md#trace-context-propagation-traceparent) ·
[Transactional outbox](../concepts.md#transactional-outbox) ·
[Alembic migration](../concepts.md#alembic-migration)

## 4. Code walkthrough

1. `migrations/versions/0002_outbox_traceparent.py`: one `ALTER TABLE ... ADD COLUMN`.
2. `services/payments_api/models.py` and `repositories/payments.py`: `OutboxRow.traceparent`
   and an optional `traceparent` argument on `add_outbox`.
3. `libs/events/schemas.py`: `EventEnvelope.traceparent`, default `None`, with a comment saying
   it is internal.
4. `services/outbox_relay/relay.py`: the query selects the column, `encode_event` puts it in
   the message (also for internal `webhook.resend` instructions).
5. `services/webhook_dispatcher/deliver.py`, `_post`: `model_dump_json(exclude={"traceparent"})`.
6. Tests: `tests/unit/test_webhook_dispatcher.py` (encoding carries the value; the merchant
   body never does) and `tests/integration/test_outbox_relay.py` (real PostgreSQL: the relay
   copies the column into the message).

## 5. What went wrong and how it was fixed

- Nothing failed, but one thing was nearly missed: the envelope on Kafka and the body sent to
  a merchant are the same object. Adding a field to the envelope would have silently added it
  to every signed webhook. The exclusion in `_post` and its test exist because of that.
- The first local run had no Kafka broker. Before merging, the whole suite was run again with
  a real Kafka 3.8.0 (the version in Compose), Redis and PostgreSQL 16, all installed locally.

## 6. Check it yourself

```bash
make install
.venv/bin/pytest tests/unit/test_webhook_dispatcher.py -k "trace or merchant_body"
TEST_DATABASE_URL=postgresql+asyncpg://... .venv/bin/pytest tests/integration/test_outbox_relay.py -k trace_context
```

## 7. Interview questions

1. **How does a trace survive an asynchronous hand-off?** The id is stored with the work
   (here a column, then the Kafka message) and the next step continues the trace from it.
2. **Why not just put it in the event payload?** The payload is the merchant-facing contract;
   internal plumbing does not belong in a signed, versioned body.
3. **What happens to old rows?** They have `NULL`, and downstream code starts a new trace.
4. **Does the trace break when a webhook is retried hours later?** No. The retry message wraps
   the whole envelope, `traceparent` included, so every attempt knows the original trace.
5. **Is this migration safe on a busy table?** Yes. Adding a nullable column with no default only
   changes the catalogue in PostgreSQL; no rows are rewritten. It does need a brief exclusive
   lock, so it can queue behind a long transaction.
