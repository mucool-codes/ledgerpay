# 02. Payments core: API, state machine, ledger postings, idempotency, row locks

Thread: Payments core (wave 1). Covers spec stages 1 and 2. Read [`../concepts.md`](../concepts.md)
alongside, and [ADR 003](../../adr/003-read-committed-plus-row-locks.md) and
[ADR 004](../../adr/004-idempotency-claim-then-work-and-three-phase-create.md).

## 1. What was built

Merchants, API keys, payments and refunds now work end to end through a FastAPI service
(`services/payments_api`): create and authorize with the bank, capture (all or part), void,
refund (all or part, several times), balance, payment list and history, and the webhook
delivery log with a re-send endpoint. Every money movement posts a balanced double-entry
transaction through `libs/ledger`, every status change writes an audit row and an outbox row
in the same database transaction, and every write endpoint follows the idempotency contract.
Concurrency is controlled with row locks, and tests prove 1,000 identical create requests make
one payment and 100 parallel refunds never refund more than was captured.

## 2. Why it was designed this way

- **Posting rules written first, in plain numbers** (`docs/ledger.md`), then a pure function
  per rule (`libs/ledger/posting.py`) with no database in it. Pure code is easy to test with
  exact examples and with Hypothesis. A second layer (`store.py`) writes the legs to the tables.
- **Fee rounding is one rule**: `(amount * 200 + 5000) // 10000`, round half up. The merchant's
  share is `amount - fee` by subtraction, so the pieces always add up to the amount. Refunds
  give the fee back pro rata on the *running total*, so any order and size of partial refunds
  returns exactly the original fee. Rejected: rounding each refund's fee on its own, which
  drifts by a paisa now and then.
- **Four layers in the API**: routes parse, services decide, repositories hold SQL, models are
  tables. `libs/ledger/store.py` is the one place that writes ledger rows.
- **Isolation level**: READ COMMITTED plus `SELECT ... FOR UPDATE` on the payment, not
  SERIALIZABLE ([ADR 003](../../adr/003-read-committed-plus-row-locks.md)).
- **Create is three phases and the acquirer request id is the payment id**
  ([ADR 004](../../adr/004-idempotency-claim-then-work-and-three-phase-create.md)). The first
  design had the bank call inside one transaction; thinking through a crash after the bank
  approved showed we could lose an authorization we never recorded, so the payment is saved as
  `created` first.
- **Repeated partial refunds are allowed** (the plan's state list would have rejected a second
  one). A second partial refund is not a status change, so it writes an audit row but is not
  checked as a transition.
- **A bank that does not answer is not an error to the merchant.** The payment returns as
  `created` with reason `acquirer_timeout`; a background job asks the bank again with the same
  request id.
- **Outbox payload = the event's `data` object**, event id = outbox id, as agreed with the
  Events thread. Re-send is one outbox row of type `webhook.resend`, so the API never talks to
  Kafka.

### Addendum: telling the bank what moved (follow-up PR)

Capture, refund and void are ledger operations on our side, but the bank's settlement file
must show the money that really moved, or the reconciler would flag every partial capture.
So after our transaction commits, `PaymentService._report` calls the mock acquirer
(`POST /v1/captures`, `/v1/refunds`, `/v1/voids`). The request ids are derived from our own ids
(`cap_<payment>`, `rep_<refund>`, `void_<payment>`), so a retry reuses them and the bank
stays idempotent. It is best effort and never fails the merchant's request: a lost report
is logged and shows up as a real mismatch for the reconciler. An idempotent replay does not
report again. `authorize` now also sends `payment_id` and `merchant_id` so the settlement
file carries them. Test: `tests/integration/payments_api/test_acquirer_reports.py`.

## 3. Concepts used

[Double-entry ledger](../concepts.md#double-entry-ledger),
[Idempotency key](../concepts.md#idempotency-key),
[Row lock (SELECT FOR UPDATE)](../concepts.md#row-lock-select-for-update),
[Isolation level](../concepts.md#isolation-level-read-committed),
[Optimistic locking](../concepts.md#optimistic-locking),
[Payment state machine](../concepts.md#payment-state-machine),
[Transactional outbox](../concepts.md#transactional-outbox),
[Rounding half up](../concepts.md#rounding-half-up),
[Cursor pagination](../concepts.md#cursor-pagination),
[Property-based testing](../concepts.md#property-based-testing),
[Timeout reconciliation](../concepts.md#timeout-reconciliation-the-resolver).

## 4. Code walkthrough

A `POST /v1/payments/{id}/capture` flows through:

1. `main.py`: `create_app` wires the container; the middleware gives the request an id
   (`X-Request-Id`) and binds it to the logs. `errors.py` turns every failure into the one
   error shape.
2. `routes/payments.py`: parses the body (`schemas.py` accepts only strict positive integers),
   asks `deps.py` for the authenticated merchant (`auth.py` hashes the bearer token with
   SHA-256 and looks the hash up) and the `Idempotency-Key`, builds a request hash, and calls
   the service.
3. `services/payments.py` `PaymentService.capture`: defines the work and hands it to
   `Idempotency.run`.
4. `services/idempotency.py`: `claim` (insert-or-read the key, in its own transaction), then
   one transaction in which the work runs and the key is marked completed.
5. Inside the work: `_locked` loads the payment `FOR UPDATE`; `_transition` asks
   `state_machine.py` whether `authorized -> captured` is allowed (else 409) and writes the
   audit row; `libs/ledger/posting.capture_legs` computes the legs; `libs/ledger/store.post_transaction`
   inserts the transaction and entries; `services/events.py` writes the outbox row.
6. At commit, the database's deferred trigger re-checks that the entries balance.

Create (`PaymentService.create`) differs in the three phases described in ADR 004, and
`services/resolver.py` finishes payments the bank left undecided. Refunds use
`posting.refund_legs` with the payment's running refunded total. Webhook log and re-send are
in `services/webhooks.py`. The acquirer HTTP client is `acquirer.py`; its contract is at the top
of that file.

## 5. What went wrong and how it was fixed

- **Tests and posting code arrived together.** The spec says tests first for money paths. The
  posting rules and their unit tests were written in one step rather than as a strict
  red-then-green cycle, so I cannot claim I watched them fail first. The concurrency and
  idempotency tests were written against the finished service, and then run repeatedly.
- **Docker Compose anchors do not cross files.** The first compose block for the API used the
  shared `x-app` anchor from the main compose file; `docker compose config` rejected it
  ("unknown anchor"). The block now repeats the environment explicitly.
- **100 parallel refunds: the "rejected" ones were 409, not 422.** The test expected every
  rejected refund to be an amount error. Once the payment is fully refunded its status is
  `refunded`, so late requests are stopped earlier by the state machine (409). Both are correct;
  the test now accepts either code and checks that exactly the captured amount was refunded.
- **The first version of the race test only committed one refund.** It built refund ids from a
  truncated string, which collided on the primary key, so nine of ten sessions failed for the
  wrong reason and no race showed. Using real generated ids fixed it. The corrected test shows
  the lost update: every unlocked session reads "0 refunded", all write, and the payment row
  says 10,000 refunded while far more was refunded.
- **The trigger alone is not enough.** The deferred refund-total trigger looks only at rows it
  can see at commit. Under READ COMMITTED, two transactions committing at the same moment do not
  see each other's uncommitted refund rows, so in principle both pass. The row lock is
  therefore the real guard and the trigger the backstop. (I did not manage to make that exact
  interleaving fail in a test; the lost-update test above is what I can show.)

## 6. Check it yourself

Needs Python 3.12 and Docker (or a Postgres 16 and `TEST_DATABASE_URL`).

```bash
make install
make test                      # everything, integration tests start Postgres in Docker
.venv/bin/pytest tests/unit tests/property -q          # no database needed
TEST_DATABASE_URL=postgresql+asyncpg://user@localhost:5432/empty_db \
  .venv/bin/pytest tests/integration/payments_api -q   # against your own empty database
```

Expect all tests to pass. The ones to read: `test_idempotency.py::test_1000_concurrent_identical_creates_make_one_payment`,
`test_concurrency.py::test_100_parallel_refunds_never_exceed_the_captured_amount`,
`test_concurrency.py::test_the_race_the_row_lock_prevents`,
`test_random_operations.py` (1,000 random operations per seed, three seeds).

Run the API by hand (after `make up`, `docker compose -f infra/docker-compose.yml up -d payments-api`,
or natively):

```bash
python -m scripts.seed      # two test merchants; keys are in scripts/seed.py
uvicorn services.payments_api.main:create_default_app --factory --port 8000
export LEDGERPAY_KEY=...   # the dev key for merchant A is in scripts/seed.py
curl -s -XPOST localhost:8000/v1/payments \
  -H "Authorization: Bearer $LEDGERPAY_KEY" \
  -H 'Idempotency-Key: demo-1' -H 'content-type: application/json' -d '{"amount": 50000}'
```

Without the mock acquirer running, the payment comes back `created` (bank unreachable); with it,
`authorized`. Send the same request again: same body, header `Idempotent-Replayed: true`.
`docs/openapi.json` is the generated API reference; `python -m scripts.export_openapi` rewrites
it and a unit test fails if it is stale.

What I ran while building this: all tests above against a local PostgreSQL 16 started by
hand (this build environment has no Docker daemon), and the API by hand with `uvicorn` against
that database. The Docker image build and the compose block are checked by CI, not here.

## 7. Interview questions

1. **How do you make `POST /payments` safe to retry?** An `Idempotency-Key` header. The first
   request inserts the key as in-progress (only one concurrent insert wins), does the work and
   stores the response. A retry with the same key and body gets the stored response; the same
   key with a different body gets 422; a retry while the first is running gets 409. A crashed
   request leaves the key locked until a timeout, then a retry resumes it.
2. **Two refunds arrive at the same moment. How do you keep the total at or below the captured
   amount?** Each refund starts with `SELECT ... FOR UPDATE` on the payment row, so the second
   waits for the first to commit and then sees the new refunded total. A deferred trigger
   re-checks the sum at commit as a safety net.
3. **Why not SERIALIZABLE?** It would also be correct, but callers must retry aborted
   transactions and aborts pile up on a hot payment. A row lock gives the same safety with
   waiting instead of failing, and only for the one payment involved.
4. **What happens if the bank approves a payment but your server dies before saving it?** We
   save the payment as `created` before calling the bank and use the payment id as the bank's
   request id. A background job asks the bank for the result by that id, so a late approval is
   applied once, and the bank is idempotent so re-sending cannot authorize twice.
5. **How do you keep the ledger correct when you refund 1 paisa at a time?** Fees are returned
   pro rata on the running refunded total, using integer round-half-up, so the pieces always
   add up to the original fee; the property tests run many random splits and check every
   posting balances and a full refund nets to zero.
