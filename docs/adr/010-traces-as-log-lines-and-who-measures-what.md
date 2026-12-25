# ADR 010: Traces are log lines, and nobody measures their own failure

Status: accepted (Observability thread)

## Context

The spec asks for OpenTelemetry traces across API, database, outbox, Kafka and dispatcher, but
names no tool to store or view them. Adding one (Jaeger, Tempo) needs Mukul's approval and more
memory on a host with about 4 GB. The spec also asks for outbox lag and consumer lag, and
somebody has to measure them.

## Decision 1: export each span as one JSON log line

`LEDGERPAY_TRACE_EXPORT=log` writes every finished span to the service's normal log.
`scripts/show_trace.py` reads those logs and prints a trace as a tree, by payment id or trace id.

- Rejected: adding Jaeger or Tempo (a tool the spec does not list).
- Rejected: proving the trace only in a test. It would show nothing on a running system.
- Cost: no search screen and no timeline picture. The code uses the standard OpenTelemetry SDK,
  so moving to a real trace store later means replacing one exporter in `configure_tracing`.
- Spans are bulky. On AWS the logs go to CloudWatch, which bills by volume, so the production
  Compose file keeps 1 trace in 100. The first service decides and the others follow, so a trace
  is always whole or absent. To investigate one payment there, raise
  `LEDGERPAY_TRACE_SAMPLE_RATIO` and repeat the call.

## Decision 2: a trace starts at our API and follows an event for its whole life

- A `traceparent` header from a merchant is ignored. Callers are outside our trust boundary;
  honouring it would let them pick our trace ids and force sampling. We send none to merchants
  or the bank either.
- Webhook retries stay in the original trace even hours later. The alternative, a new trace
  linked to the old one, is common for long waits, but here one tree per API call is the point.
- Each API call is its own trace. Create and capture of one payment are two traces, joined by
  the `payment_id` on their spans; `show_trace.py --payment` prints both.
- When the bank times out and the background resolver settles the payment later, that event
  starts a new trace, because the resolver is not part of any request.

## Decision 3: measure a service from outside it

The API measures the outbox lag, and the relay measures the dispatcher's Kafka lag. If the relay
measured its own backlog, a dead relay would silence the very graph that should show it. When a
measurement fails, the gauge becomes NaN (a gap in the graph) and does not keep its last value.

## Decision 4: labels are few and fixed

No merchant or payment labels, and routes appear as templates. `/metrics` on the API needs no
key, as the spec says, and is therefore public wherever the API is. It holds totals only: no ids
and no amounts. A real deployment would block it at the load balancer.
