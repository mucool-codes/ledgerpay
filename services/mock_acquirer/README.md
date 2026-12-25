# Mock acquirer (the fake bank)

Port 8090, no database, state in memory (a restart forgets everything). Contract agreed with
the payments-core thread.

## Calls

| Call | Purpose |
| --- | --- |
| `POST /v1/authorize` | Header `X-Acquirer-Request-Id` (required, <= 255 chars). Body `{"amount": int paise > 0, "currency": "INR"}`; optional `payment_id`, `merchant_id` (copied into the settlement file) and `simulate` (test hook, see below). Returns 200 `{"request_id", "status": "approved" / "declined" / "pending", "acquirer_ref", "reason"}`. |
| `GET /v1/authorizations/{request_id}` | Same body for the current result. 404 if the bank never saw the id. `pending` until a delayed result is ready. |
| `POST /v1/captures`, `POST /v1/refunds` | Header `X-Acquirer-Request-Id` (a new id per action, reused on retry). Body `{"authorization_request_id", "amount", optional payment_id, merchant_id}`. 200 `{request_id, status: "captured" / "refunded", acquirer_ref, amount}`. Captures add up to at most the authorized amount, refunds to at most the captured amount (422 otherwise). 404 unknown authorization, 409 not approved or voided. |
| `POST /v1/voids` | Same header. Body `{"authorization_request_id"}`. 200 `{status: "voided"}`. 409 once anything is captured. |
| `GET /v1/settlement` | CSV, one row per approved authorization: `acquirer_ref,request_id,payment_id,merchant_id,amount,currency,settled_on,captured_amount,refunded_amount,state`. `amount` is the authorized amount; `state` is `authorized`, `captured`, `voided`, `refunded` or `partially_refunded`. Declined authorizations have no row. `payment_id` and `merchant_id` are empty unless the caller sent them, so join on `request_id`. |
| `GET /healthz` | Liveness. |

Idempotent on the request id: the same id with the same body always returns the same answer
and never creates a second authorization. The same id with a different amount or currency is
422. A concurrent burst of the same id still creates one authorization.

The payments side reports captures, refunds and voids to the bank after they commit, each with
its own request id, so the settlement file reflects the money that really moved.

## Failure modes

Chosen per new request id, either by probability (config) or forced with `simulate`:

| Outcome | What the caller sees | What the bank holds |
| --- | --- | --- |
| `approve` | 200 approved | approved record |
| `decline` | 200 declined, `reason` is `insufficient_funds`, `do_not_honor` or `card_declined` | declined record |
| `slow` | 200 after `slow_delay_s` | record, `pending` until the delay is over |
| `timeout_approved` | 504 after `timeout_delay_s` (callers give up first) | **approved** record: lookup says `pending`, then `approved`. A late approval is real. |
| `timeout_lost` | 504 after `timeout_delay_s` | nothing: lookup says 404, so the caller may safely start over |
| `error` | 503 at once | nothing; a retry rolls again |

## Admin (no auth; internal network only)

`GET/PUT /admin/config` (probabilities `p_error`, `p_timeout_lost`, `p_timeout_approved`,
`p_slow`, `p_decline`, delays, `seed`), `POST /admin/reset`, `GET /admin/calls`,
`POST/DELETE /admin/settlement/inject` (`{"kind": "missing" | "wrong_amount" | "duplicate",
"request_id", "delta"}`; `request_id` is the authorize id; `wrong_amount` shifts `captured_amount`, or `amount` when nothing is captured). The same settings can be given as
`MOCK_ACQUIRER_P_DECLINE=0.1` style environment variables.

Run: `python -m services.mock_acquirer`, or `docker compose -f infra/docker-compose.yml up mock-acquirer`.
