# Mock acquirer (the fake bank)

Port 8090, no database, state in memory (a restart forgets everything). Contract agreed with
the payments-core thread.

## Calls

| Call | Purpose |
| --- | --- |
| `POST /v1/authorize` | Header `X-Acquirer-Request-Id` (required, <= 255 chars). Body `{"amount": int paise > 0, "currency": "INR"}`; optional `payment_id`, `merchant_id` (copied into the settlement file) and `simulate` (test hook, see below). Returns 200 `{"request_id", "status": "approved" / "declined" / "pending", "acquirer_ref", "reason"}`. |
| `GET /v1/authorizations/{request_id}` | Same body for the current result. 404 if the bank never saw the id. `pending` until a delayed result is ready. |
| `GET /v1/settlement` | CSV: `acquirer_ref,request_id,payment_id,merchant_id,amount,currency,settled_on`, one row per approved authorization. |
| `GET /healthz` | Liveness. |

Idempotent on the request id: the same id with the same body always returns the same answer
and never creates a second authorization. The same id with a different amount or currency is
422. A concurrent burst of the same id still creates one authorization.

Capture, void and refund are ledger-only on the payments side. The settlement file therefore
lists the **authorized** amount; `POST /admin/settlement/settle` changes the settled amount
for one request id (for example after a partial capture).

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
"request_id", "delta"}`), `POST /admin/settlement/settle`. The same settings can be given as
`MOCK_ACQUIRER_P_DECLINE=0.1` style environment variables.

Run: `python -m services.mock_acquirer`, or `docker compose -f infra/docker-compose.yml up mock-acquirer`.
