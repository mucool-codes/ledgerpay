# ADR 009: The trace context travels in the outbox row

Status: accepted (Observability thread)

## Context

The spec wants one trace from the API through the database, the outbox, Kafka and the
dispatcher. Those steps run in three different processes at three different times: the API
writes an outbox row and answers, the relay publishes it some milliseconds later, the
dispatcher delivers it later still (hours, after retries). A trace id held in memory cannot
cross that gap.

## Options considered

1. **A Kafka message header** (`traceparent`), the usual OpenTelemetry way. The API does not
   talk to Kafka, so the value would still need a home in the outbox row; and the publisher
   interface, the retry messages and the dead-letter messages would all need to learn about
   headers.
2. **Inside the event `payload` JSON.** No migration, but the payload is the merchant-facing
   `data` object, validated with `extra="forbid"`; mixing plumbing into it is the kind of
   shortcut that leaks into the merchant's signed body.
3. **A nullable `traceparent` column on `payments.outbox`, copied into an optional
   `traceparent` field of the Kafka envelope.** One new column, one new optional field; the
   envelope is already what retry and dead-letter messages wrap, so the value follows the
   event through every retry for free.

## Decision

Option 3. The column holds the standard W3C `traceparent` string. The relay copies it into
the envelope. The dispatcher's merchant-facing body is built with
`exclude={"traceparent"}`, and a test (`test_the_merchant_body_never_contains_the_trace_context`)
fails if that exclusion is ever removed, because the field is internal and the body is signed.

## Consequences

- A migration (`0002`). Old rows and rows written without tracing have `NULL`, and everything
  downstream treats `NULL` as "start a new trace".
- Anything that builds an envelope for merchants must leave `traceparent` out.
- The trace of a retry that happens six hours later still joins the original trace, because
  the retry message wraps the same envelope. Whether that is desirable (one very long trace)
  is covered in ADR 010.
