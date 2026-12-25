# 07. Observability: metrics, one trace per request, and a dashboard

Thread: Observability (wave 2, spec stage 5, first half; the k6 load tests come with the proof
thread). Read [`../concepts.md`](../concepts.md) alongside, entry
[07a](07-trace-context-in-the-outbox.md) first, and
[ADR 010](../../adr/010-traces-as-log-lines-and-who-measures-what.md).

## 1. What was built

Every service now publishes **metrics** that Prometheus collects every 5 seconds, and one Grafana
dashboard shows them. Every API request starts a **trace** that continues through the database,
the outbox, Kafka and the webhook delivery, so a script can print the full story of one payment.
Log lines written inside a trace carry its `trace_id`.

## 2. Why it was designed this way

- **Metrics say that something is wrong, traces and logs say where.** Metrics are totals, cheap to
  keep, with no payment or merchant ids in them. To ask about one payment, use its trace.
- **Traces are written as log lines.** The spec names no trace viewer, and adding one needs
  approval, so `scripts/show_trace.py` rebuilds the tree from the logs (ADR 010).
- **Nobody measures their own failure.** The API measures how far the relay is behind, and the
  relay measures how far the dispatcher is behind. A dead service cannot report that it is dead.
- **Other threads' code changed as little as possible.** The work is in `libs/common/telemetry`;
  each service only calls it.
- **No instrumentation packages.** OpenTelemetry offers ready-made ones for SQLAlchemy and httpx.
  They record more than we want (such as full URLs, where a merchant may keep a token), and the
  two small wrappers here are easy to read.

## 3. Concepts used

[Counter, gauge and histogram](../concepts.md#counter-gauge-and-histogram) ·
[Label cardinality](../concepts.md#label-cardinality) ·
[Percentiles (p50, p95, p99)](../concepts.md#percentiles-p50-p95-p99) ·
[Span, trace and sampling](../concepts.md#span-trace-and-sampling) ·
[Consumer lag](../concepts.md#consumer-lag) ·
[Trace context propagation](../concepts.md#trace-context-propagation-traceparent)

## 4. Code walkthrough

Follow one `POST /v1/payments`.

1. `libs/common/telemetry/http.py`, `TelemetryMiddleware`: the outermost layer of the API. It
   starts the trace, and at the end counts the request and records how long it took.
2. `libs/common/telemetry/db.py`: SQLAlchemy calls these hooks around every statement, which adds
   the `db INSERT` and `db SELECT` spans. `TracedClient` in `http.py` adds the call to the bank.
3. `services/payments_api/repositories/payments.py`, `add_outbox`: stores `current_traceparent()`
   in the outbox row. This is where the trace leaves the API.
4. `services/outbox_relay/relay.py`, `_publish_span`: one span per row, because one batch mixes
   rows from many traces. The Kafka message then names *this* span as its parent.
5. `services/webhook_dispatcher/deliver.py`: `handle_payment_event` and `handle_retry` continue
   the trace with `resumed_span`. Every attempt is also counted by outcome and attempt number.
6. `libs/common/telemetry/samplers.py`: the background measurements (outbox lag, payments by
   status, Kafka lag). `metrics.py` lists every metric in one place.
7. `infra/grafana/provisioning/dashboards/ledgerpay.json`: the dashboard, loaded by Grafana at
   start. A unit test fails if it queries a metric that does not exist or leaves one out.

A real result is saved in [`../../results/trace-one-payment.txt`](../../results/trace-one-payment.txt).
In its first trace, find `POST /v1/payments` at the top, the bank call (`acquirer POST`), and the
two events below it, each with `outbox publish`, then `webhook deliver`, then `merchant POST`.

## 5. What went wrong and how it was fixed

- **Every request was traced twice.** A test that expected one span got five. Recent FastAPI
  versions trace requests by themselves as soon as OpenTelemetry is set up. Its spans also
  accept a caller's trace id. It is now switched off with `telemetry={"tracing": False}`.
- **Webhook URLs were being logged.** Reading the dispatcher's real output showed
  `HTTP Request: POST http://.../webhook`: the httpx library logs every full URL by itself, past
  our redaction. A merchant's URL can contain a token. `configure_logging` now silences it, and a
  test covers it. Lesson: read the real output of a running service, not only your own log calls.
- **CI failed a test that passed locally.** To save time I had run the test files in separate
  groups. In CI they share one process, and OpenTelemetry's set-up is global to a process, so an
  older test ran with tracing on for the first time. It expected the relay to pass the trace
  string on unchanged, but the relay now adds its own span, which changes the span id and keeps
  the trace id. The test now checks the trace id, which is what matters.
- **I damaged two files while combining branches.** A search-and-replace meant to clean up merge
  markers matched too much and cut `relay.py` and `deliver.py` short. The linter caught it at
  once, and I restored both from git and applied the changes again.

## 6. Check it yourself

```bash
make install
.venv/bin/pytest tests/unit/test_telemetry.py
# The trace through a real Kafka (also needs PostgreSQL, see entry 04):
TEST_KAFKA_BOOTSTRAP=localhost:9092 .venv/bin/pytest tests/integration/payments_api/test_observability.py

# On the full stack, as CI does it: makes a payment, checks Prometheus and Grafana, prints its traces.
infra/check_compose_health.sh && infra/check_observability.sh
```

Expected: tests pass, and the last command prints lines starting with `ok:` and then two trees,
one for create and one for capture. The dashboard is at <http://localhost:3000>, named Ledgerpay.
To see an alarm, run `docker compose -f infra/docker-compose.yml stop outbox-relay`, make a
payment, and watch "Outbox lag" climb.

## 7. Interview questions

1. **How do you follow one request through a message queue?** Save the trace context with the
   work. Here it goes into the outbox row, then the Kafka message, and each service continues it.
2. **Why is there no `merchant_id` label on the metrics?** Every distinct label value creates new
   time series that Prometheus holds in memory. Ids belong in logs and traces.
3. **Why does the API measure the relay's backlog?** If the relay did it, the number would vanish
   exactly when the relay died.
4. **Why a histogram for latency, and not an average?** An average hides the slow few. Buckets let
   Prometheus estimate p99, and buckets from several servers can be added together.
5. **What does sampling cost you?** With 1 trace in 100, the one you need is probably missing.
   Metrics are never sampled, so problems still show, and you can raise the ratio to look closer.
