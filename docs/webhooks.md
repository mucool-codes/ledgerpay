# Webhooks: what a merchant can rely on

Ledgerpay delivers every payment and refund event to the merchant's `webhook_url` as an HTTPS
POST with a JSON body (`event_id`, `event_type`, `version`, `occurred_at`, `data`). Money
amounts are integers in paise.

## Verify the signature

Header `Ledgerpay-Signature: t=<unix seconds>,v1=<hex>`, where `v1` is HMAC-SHA256 of
`"<t>.<raw body>"` with your webhook secret. Compare in constant time and reject a `t` older
than 5 minutes. Sample code: `services/webhook_dispatcher/signing.py` (`verify`).

## What is guaranteed

- **At least once.** An event can arrive more than once (a crash, a retry after a timeout).
  Apply it once by remembering `event_id` (also sent as the `Ledgerpay-Event-Id` header).
- **Success** is any 2xx within 5 seconds. Anything else, or a timeout, is a failed attempt.
- **Your URL must be reachable on the public internet.** It is checked before every attempt; a
  host that does not resolve, or resolves to a private address, is a failed attempt. Redirects
  are not followed, so a 3xx answer is a failure too.
- **Retries:** 7 attempts in total, waiting about 10 s, 1 min, 5 min, 30 min, 2 h and 6 h
  between them (each wait varies by plus or minus 20%). After the 7th failure the event is
  dead-lettered. Every attempt is visible at `GET /v1/webhook_deliveries`, and a dead-lettered
  event can be re-sent with `POST /v1/webhook_deliveries/{id}/retry` (one immediate attempt).

## Ordering: read this

- **While deliveries succeed,** one payment's events arrive in the order they happened.
- **While a delivery is failing and waiting for a retry, ordering is not guaranteed.** Later
  events of the same payment are still sent, so you can receive `payment.captured` before an
  earlier `payment.authorized` that is being retried. A re-sent event also arrives late.
- **So order by `occurred_at`,** not by arrival time, and treat `data.status` as the state at
  that moment. Your handler must not assume the previous event has been seen.

Reasons and alternatives: `docs/adr/006-webhook-retry-design.md`.
