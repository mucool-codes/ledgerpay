# 04. Events: outbox relay, Kafka and signed webhooks

Thread: Events (wave 1, spec stage 3). Read [`../concepts.md`](../concepts.md) alongside, and
[ADR 005](../../adr/005-outbox-relay-ordering-with-skip-locked.md) and
[ADR 006](../../adr/006-webhook-retry-design.md).

## 1. What was built

Two small services. The **outbox relay** reads events that the payments API wrote into
`payments.outbox` and publishes them to the Kafka topic `payments.events.v1`, keyed by
payment id, marking each row published only after Kafka confirmed it. The **webhook
dispatcher** reads that topic, signs each event with HMAC-SHA256 and POSTs it to the
merchant's URL. A failed attempt goes to a retry topic with a growing wait (about 10 s,
1 min, 5 min, 30 min, 2 h, 6 h); after the 7th failed attempt the event lands in the
dead-letter topic. Every attempt is written to `webhooks.webhook_deliveries`, which is the
merchant's delivery log.

## 2. Why it was designed this way

- **Outbox, not "write then call Kafka".** The payments API never talks to Kafka; it writes
  the event in the same database transaction as the money change, so a crash cannot leave
  "money moved but no event" or the reverse. The relay is the only thing that talks to Kafka,
  and it may publish a row twice after a crash (at-least-once). Consumers cope.
- **Ordering per payment with several relays.** The spec asks for `SKIP LOCKED` (so relays do
  not wait for each other) and for order per payment. Together they break: a relay skips a
  locked first event and takes the second. Fix: a row is eligible only when no earlier row of
  the same payment is still unpublished. Cost: one event per payment per batch. Rejected: a
  single relay, an advisory lock per payment. See ADR 005.
- **Retry on a Kafka topic with an in-memory delay queue**, not sleeping in the consumer, so
  a 6-hour wait does not block a 10-second one. Offsets are committed only up to the lowest
  unfinished message. See ADR 006.
- **Crash-safe order of steps:** POST, publish the next retry (or dead letter), record the
  attempt, commit the offset. Any crash repeats work; none loses it.
- **Idempotent consumer:** the delivery log doubles as the "already handled" memory, with
  `UNIQUE (event_id, attempt)` as the last guard. Merchants can also de-duplicate on the
  `Ledgerpay-Event-Id` header.
- **Known limit, stated plainly (also for merchants in [`../../webhooks.md`](../../webhooks.md)):** order per payment holds when nothing fails. If event 1
  fails and waits for a retry, event 2 is still delivered, so a merchant can see them
  swapped. Each event carries `occurred_at` so the merchant can sort. Holding event 2 back
  would need the payment id in the delivery log (a schema change) and would let one dead URL
  stall a payment's whole stream. Recorded in ADR 006.
- **Re-send** goes through the outbox too (agreed with the payments core thread): the API
  inserts a `webhook.resend` row and the dispatcher makes one fresh attempt. The API never
  touches Kafka.
- **No new tools or services.** aiokafka, httpx and SQLAlchemy were already in the spec. The
  edits to shared files are: a Kafka service in the CI integration job, `aiokafka.*` in
  mypy's ignore list (the library ships no type information), and the two compose blocks for
  these services.

## 3. Concepts used

[Transactional outbox](../concepts.md#transactional-outbox) ·
[SKIP LOCKED](../concepts.md#select--for-update-skip-locked) ·
[At-least-once delivery](../concepts.md#at-least-once-delivery-and-idempotent-consumers) ·
[Kafka partition key](../concepts.md#kafka-topic-partition-and-key) ·
[Consumer group and offset commit](../concepts.md#consumer-group-and-offset-commit) ·
[HMAC webhook signature](../concepts.md#hmac-webhook-signature) ·
[Exponential back-off with jitter](../concepts.md#exponential-back-off-with-jitter) ·
[Dead-letter queue](../concepts.md#dead-letter-queue)

## 4. Code walkthrough

Follow one event from the database to the merchant.

1. `services/outbox_relay/relay.py`: `SELECT_BATCH` is the query (read the comment above it).
   `relay_once` is one transaction: select and lock, `encode_event` (validates against
   `libs/events`, key = payment id), `publisher.publish_batch` (waits for every ack), then
   `MARK_PUBLISHED`. `run_relay` loops and stops cleanly when told to.
2. `services/outbox_relay/kafka.py`: the producer with `acks=all` and idempotence on.
   `__main__.py` handles SIGTERM by finishing the batch in flight (up to 20 s).
3. `services/webhook_dispatcher/runner.py`: `run_main_consumer` reads `payments.events.v1`,
   partitions in parallel, messages within a partition one by one, then commits offsets.
   `run_retry_consumer` reads `webhooks.retry.v1` into the delay queue.
4. `services/webhook_dispatcher/deliver.py`: `Deliverer.handle_payment_event` (skip
   duplicates, or hand a `webhook.resend` instruction to `_handle_resend`) and
   `handle_retry`. Both end in `_deliver`: look up the merchant, `_post` (sign, 5-second
   timeout, success = any 2xx), on failure publish the retry or the dead letter, then
   `_record`.
5. `services/webhook_dispatcher/signing.py`: `sign` builds
   `t=<unix>,v1=<hex HMAC of "<t>.<body>">`; `verify` is the receiver's side (constant-time
   compare, 5-minute replay window).
6. `backoff.py`: the schedule and the jitter (plus or minus 20%). `scheduler.py`: the delay
   queue and the "commit only up to the lowest unfinished" rule. `messages.py`: the retry and
   dead-letter message shapes. `config.py`: settings, including a shortened retry schedule
   for tests and demos.
7. Tests: `tests/unit/test_webhook_dispatcher.py` (signing, schedule, delay queue, encoding),
   `tests/integration/test_outbox_relay.py` (real Postgres, in-memory Kafka),
   `tests/integration/test_webhook_delivery.py` (real Postgres, fake merchant),
   `tests/integration/test_events_kafka.py` (real Postgres and real Kafka, end to end),
   `tests/integration/payments_api/test_webhook_pipeline.py` (events written by the real
   payments API, carried by the relay and dispatcher code, including a re-send through
   `POST /v1/webhook_deliveries/{id}/retry`; Kafka replaced by a list).

Receiver snippet for the README (the proof thread will copy it):

```python
import hmac, hashlib, time


def verify(secret: str, body: bytes, header: str, tolerance: int = 300) -> bool:
    parts = dict(p.split("=", 1) for p in header.split(","))
    t, given = int(parts["t"]), parts["v1"]
    if abs(time.time() - t) > tolerance:
        return False  # too old: possible replay
    expected = hmac.new(secret.encode(), f"{t}.".encode() + body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, given)
```

## 5. What went wrong and how it was fixed

- **The naive query reordered events.** I first wrote the plain `SKIP LOCKED` query, as the
  spec describes, and ran the two-relay ordering test against it: it failed, with one
  payment's events out of order. The `NOT EXISTS` filter fixed it. Lesson: two requirements
  can each be right and wrong together; write the test that combines them.
- **My own test assumed one call publishes a whole payment.** With the fix a batch takes one
  event per payment, so a test expecting three events from one call failed. The test now
  drains the relay in a loop. The behaviour is in ADR 005.
- **The dead-letter test looked for the wrong field.** Dead-letter messages wrap the event
  (`{"event": {...}}`), so reading `event_id` at the top raised `KeyError`. Fixed in the test
  helper, not by changing the message shape.
- **The "merchant down" test saw no failed attempts.** I slept one second and then brought
  the merchant back, but a brand new consumer group takes a few seconds to join, so no
  attempt had happened yet. The test now waits until at least 20 failed attempts are in the
  log before bringing the merchant back.
- **The "kill the dispatcher" test timed out in a full run.** It killed the consumers right
  after starting them, possibly while they were still joining the group. My explanation, which
  I did not prove: a member that dies halfway through joining holds up the group until the
  group's rebalance timeout, so the restarted dispatcher got no partitions in time. I made two
  changes: the test kills only after the dispatcher has delivered something, and the
  consumers set `rebalance_timeout_ms` to 30 s (`REBALANCE_TIMEOUT_MS` in `runner.py`). After
  that the whole suite passed on every run I made (two full runs), but a flaky test here would
  point to this area first.
- **A gap found by reading the crash windows.** A crash between "publish retry" and "record
  attempt" can leave a stale retry behind an attempt that later succeeded, which would send
  one needless extra webhook. `handle_retry` now skips events that already succeeded or were
  dead-lettered, and `test_stale_retry_after_a_success_is_skipped` fails without that check
  (I switched the check off to confirm) and passes with it.
- **Not verified here:** this build machine had no Docker daemon. Tests ran against a locally
  installed PostgreSQL 16 and an Apache Kafka 3.8.0 broker in KRaft mode (the version in
  compose) started from the release tarball, on Python 3.13 (CI uses 3.12). The new Kafka
  service in `.github/workflows/ci.yml` and the two compose blocks were checked for valid
  syntax only (`docker compose config`); no container was started, so if CI or `make up`
  misbehaves, look at those first. The real back-off schedule (10 s to 6 h) is unit-tested as
  numbers, but the end-to-end tests use waits shortened to fractions of a second, so the
  spec's "merchant down for 10 minutes" check is shown here as a shortened outage; the
  full-length version belongs to the proof thread's chaos tests. Most tests fake the
  merchant with httpx's `MockTransport` (which still verifies the signature). One test,
  `test_dispatcher_and_the_real_test_merchant_server_agree`, sends to the real test merchant
  app from `tests/merchant_server` (in-process, no network) and checks it accepts the
  signature and applies the event once; the real merchant is not yet wired into the Kafka
  end-to-end tests.

## 6. Check it yourself

```bash
make install
# Postgres only (relay and delivery tests); Docker, or TEST_DATABASE_URL as in entry 01:
.venv/bin/pytest tests/unit tests/integration/test_outbox_relay.py tests/integration/test_webhook_delivery.py
# With a Kafka broker too (a KRaft broker on localhost:9092; tests create their own topics):
TEST_KAFKA_BOOTSTRAP=localhost:9092 .venv/bin/pytest tests/integration/test_events_kafka.py
```

Expected: everything passes. Without `TEST_KAFKA_BOOTSTRAP` the Kafka tests are skipped (the
skip reason says so). To watch it live after `make up`:

```bash
docker compose -f infra/docker-compose.yml logs -f outbox-relay webhook-dispatcher
# insert an outbox row by hand in psql and watch "webhook_attempt_recorded" appear, then:
# SELECT attempt, status, response_code FROM webhooks.webhook_deliveries;
```

## 7. Interview questions

1. **What is the dual-write problem and how does the outbox fix it?** Writing to the database
   and to Kafka are two systems, so one can succeed while the other fails. The outbox puts the
   event in the database in the same transaction as the change; a relay forwards it later, so
   the event exists exactly when the change does.
2. **Your relay can publish an event twice. Why is that acceptable?** Delivery is at-least-once
   end to end and every consumer is idempotent: the dispatcher keys on `event_id` through its
   delivery log, and merchants get the id in a header.
3. **How do you keep per-payment order with several relays using `SKIP LOCKED`?** Key Kafka
   messages by payment id so a payment stays on one partition, and only select a row when no
   earlier unpublished row of that payment exists, because a row locked by another relay is
   still unpublished.
4. **Why commit the Kafka offset only after recording the attempt?** If the process dies
   before the record, Kafka re-delivers the message and the work is redone. If the offset were
   committed first, a crash would lose the event.
5. **How does a merchant know a webhook is genuine and not replayed?** The HMAC covers the
   timestamp and the exact body with a secret only both sides know. The receiver recomputes it
   with a constant-time compare and rejects timestamps older than 5 minutes.
