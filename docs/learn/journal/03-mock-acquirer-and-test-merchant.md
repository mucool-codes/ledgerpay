# 03. Mock acquirer and test merchant

Thread: Mock acquirer and test merchant (wave 1). Read [`../concepts.md`](../concepts.md)
(section "Mock acquirer and test merchant") alongside.

## 1. What was built

Two small fake neighbours for the real services. `services/mock_acquirer` is a fake bank
with an HTTP API that approves, declines, goes slow, times out or errors, either by
probability or on demand, and that produces a settlement CSV which can be corrupted on
purpose. `tests/merchant_server` is a fake merchant that receives webhooks, checks the
signature and the replay window, applies each event once, and can be told to fail. Both run
in Docker Compose (`mock-acquirer` on port 8090, `test-merchant` on 8091).

## 2. Why it was designed this way

- **The contract came from the caller.** The payments-core thread proposed the HTTP shape
  (`POST /v1/authorize` with an `X-Acquirer-Request-Id` header, `GET /v1/authorizations/{id}`)
  and the mock follows it exactly. Rejected: designing it alone and making the caller adapt.
- **Two different timeouts.** A timeout leaves you not knowing what happened, so the mock has
  both kinds: `timeout_approved` (the bank approved, the answer got stuck; lookup says
  `pending`, then `approved`) and `timeout_lost` (nothing happened; lookup says 404). The spec
  requires that a late approval is neither lost nor doubled, and this is how it gets tested.
- **The bank remembers answers by request id.** The first answer is stored and returned on
  every retry. A different amount under the same id is 422. Creation happens under one lock,
  so 50 concurrent requests with one id make one authorization.
- **Failures are chosen once per request id**, by seeded dice or by the `simulate` field.
  A seed makes a "10% decline" run reproducible. The field makes a single test deterministic.
- **Memory only.** The spec says the acquirer talks to nothing, so there is no database.
  A restart forgets everything. Fine for a test double.
- **Settlement is rendered from the records, with injections applied on the way out.** The
  true records are never edited, so clearing the injections gives the honest file again.
  Capture, void and refund are ledger-only on the payments side, so the file lists
  **authorized** amounts; `/admin/settlement/settle` sets a different settled amount (for
  example after a partial capture). The reconciler thread should expect this.
- **The merchant's signature check is a separate implementation** from the dispatcher's
  signer. If both used one function, a bug in it would cancel out and every test would pass.
  A fixed test vector computed with `openssl` pins the format.
- **Failed answers apply nothing.** If the test merchant answers 500, it does not record the
  event, because the sender will retry it. Only a 2xx counts as received.
- **Ordering is checked with `occurred_at`** per payment and reported in
  `/control/summary` as `order_violations`.
- **Not done here:** capture, void or refund calls to the acquirer (payments core keeps them
  ledger-only), and any state saved across restarts.

## 3. Concepts used

Acquirer, failure injection, idempotent request id, late result lookup, settlement file,
webhook signature and replay window, idempotent consumer. All in [`concepts.md`](../concepts.md).

## 4. Code walkthrough

Following one authorization:

1. `services/mock_acquirer/app.py` `authorize`: reads the header, takes the creation lock,
   and returns the stored answer if the id was seen (422 if the body differs).
2. `pick_outcome`: a forced `simulate` value, or a seeded roll against `config.py` rates.
3. `store.py` `make_record`: saves the result with a `ready_at` time. Before that time the
   lookup `view()` says `pending`.
4. Back in `authorize`: `error` is 503; `timeout_*` sleep `timeout_delay_s` then answer 504;
   `slow` sleeps then answers normally.
5. `lookup` returns `view()` or 404. `settlement` renders `Store.settlement_csv`.

Following one webhook into the test merchant (`tests/merchant_server/app.py`):

1. `webhook` reads the **raw bytes** (the signature covers exact bytes, so re-serialized JSON
   would fail) and calls `signing.verify`: header present and well formed, HMAC equal in
   constant time (`hmac.compare_digest`), timestamp within 5 minutes.
2. A valid request is logged, then the configured behavior decides the answer
   (`ok`, `error`, `fail_next`, `delay_s`).
3. On 2xx `_apply` records the event once per `event_id` and checks per-payment order.
4. Tests read `/control/deliveries`, `/control/effects` and `/control/summary`.

## 5. What went wrong and how it was fixed

- `payments core` needed ids that are not in `libs/common/ids.py` (`acq_...`), and that file
  belongs to the Foundation. The mock builds the id from `new_ulid()` instead of changing a
  shared lib.
- Compose `include` resolves paths relative to the **included** file. A first draft copied
  the foundation's `context: ..`, which from `infra/compose/` points at `infra/`, not the repo
  root. It is `../..` in the new blocks. (Docker is not available in this build environment, so
  the containers were not started here. The separate Compose health CI job exists to prove
  the stack boots.)
- My first signature test only checked the header's shape and claimed a vector it had not
  computed. It now compares with a value produced by `openssl dgst -sha256 -hmac`.

## 6. Check it yourself

```
pip install -e '.[dev]'
pytest tests/unit/test_mock_acquirer.py tests/unit/test_merchant_server.py tests/unit/test_signing.py -q
# expect: 41 passed
python -m services.mock_acquirer &           # fake bank on :8090
curl -s -XPOST localhost:8090/v1/authorize -H 'X-Acquirer-Request-Id: a1' \
  -H 'content-type: application/json' -d '{"amount":500,"currency":"INR"}'
curl -s localhost:8090/v1/authorizations/a1  # same answer, same acquirer_ref
```

## 7. Interview questions

1. **A payment call to the bank times out. What now?** You do not know if it happened. Retry
   with the same request id or look the result up by that id; never send a new request.
2. **Why does the mock have two kinds of timeout?** Because the recovery differs: for a late
   approval you must wait and pick it up, for a lost request you may start over.
3. **Why verify the signature over the raw body?** The HMAC covers exact bytes; parsing and
   re-encoding JSON can change them and break a valid signature.
4. **Why a 5-minute window?** It limits how long a captured webhook can be replayed, while
   allowing for clock differences and delivery delay.
5. **Why use a separate verifier in the test merchant?** Two independent implementations only
   agree if both are right; one shared function can hide a shared bug.
