# ADR 006: Webhook delivery: retry topic, recording order, ordering limits, re-send

Status: accepted (Events thread)

## Context

The dispatcher must deliver at least once, retry 7 times with exponential back-off, then
dead-letter, record every attempt, and commit its Kafka offset only after recording.

## Decisions

**1. Order of side effects per attempt: POST, then publish the next step, then record, then
commit the offset.** Every crash point repeats work and never loses it. Crash after POST:
the POST happens again (merchants de-duplicate on the `Ledgerpay-Event-Id` header and the
`event_id` in the body). Crash after publishing the retry but before recording: the original
message is read again, finds no row, POSTs again, and publishes a second identical retry
message; the second one is ignored because its attempt number is already recorded.

**2. One retry topic, with an in-memory delay queue.** A retry partition mixes waits of 10
seconds and 6 hours, so blocking on the head message would hold back due messages. The
consumer reads ahead, keeps messages in a heap by `next_attempt_at`, and commits only up to
the lowest unfinished offset (`scheduler.py`). After a crash the unfinished tail is read
again, and the delivery log makes that harmless. Rejected: one topic per delay tier (more
topics than the spec lists), and sleeping in the consumer (head-of-line blocking).

**3. Idempotency by the delivery log.** A main-topic event with any recorded attempt is
skipped; a retry whose attempt number is already recorded, or whose event already succeeded
or was dead-lettered, is skipped. `UNIQUE (event_id, attempt)` is the last guard.

**4. Ordering holds on the normal path, not under failure.** One payment's events share a
partition and are delivered one after another, so they reach the merchant in order. When an
event fails and waits for a retry, the payment's *later* events are not held back, so a
merchant can see event 2 before event 1. Every event carries `occurred_at`, and the merchant
can order by it. Rejected for now: holding later events behind a failing one (needs the
payment id in the delivery log, which is a schema change, and one dead merchant URL would
then stall that payment's whole stream until the dead-letter step). This limit is also stated
in the journal and, for merchants, in `docs/webhooks.md`.

**5. Re-send** (agreed with the payments core thread). The API inserts an outbox row with
`event_type = "webhook.resend"` and payload `{"event_id", "requested_at"}`. The relay
publishes it like any row; the dispatcher loads the original event from `payments.outbox`,
checks the last attempt is `dead_lettered` and older than `requested_at` (so a duplicate
instruction is ignored), and makes **one** immediate attempt numbered after the last. Success
records `succeeded`; failure records `dead_lettered` again and writes the dead-letter topic
again. Attempt numbers never reset because of `UNIQUE (event_id, attempt)`. The API never
touches Kafka.

**6. Head-of-line blocking per partition.** A slow merchant (5 s timeout) delays other
payments on the same partition. Acceptable at this scale; the fix would be per-merchant
concurrency limits, not more partitions.

**7. Not here (other threads).** Blocking private IP ranges in webhook URLs (SSRF) is in the
hardening thread's list; the dispatcher already refuses redirects. Metrics and traces belong
to the observability thread.
