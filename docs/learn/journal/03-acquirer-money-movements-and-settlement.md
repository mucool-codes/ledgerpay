# 03 (part 3). Acquirer capture, refund and void, and a truthful settlement file

Thread: Mock acquirer and test merchant (wave 1), follow-up. Builds on
[journal 03](03-mock-acquirer-and-test-merchant.md); read
[`../concepts.md`](../concepts.md) concept "Settlement file".

## 1. What was built

The mock bank now accepts `POST /v1/captures`, `/v1/refunds` and `/v1/voids`, each idempotent
on its own `X-Acquirer-Request-Id`, with the bank's own limits (captures within the
authorization, refunds within captures, no void after a capture). The settlement CSV is now
one row per approved authorization with captured and refunded totals and a state, in the format agreed with the reconciler thread.

## 2. Why it was designed this way

- **The first version was wrong for stage 6.** Journal 03 made the file list authorized
  amounts. The spec wants zero mismatches between the ledger and this file after a load test,
  but the ledger records captured and refunded money. A partial capture, a void or a refund
  would have looked like a mismatch although nothing was wrong. The coordinator spotted this.
- **Fix: tell the bank what really happened.** The payments side reports each money movement
  to the acquirer after it commits. Agreed with the payments-core thread: a new request id per
  action, derived from the payment or refund id, the same id on retry. Rejected: having the
  reconciler guess the settled amount.
- **Best-effort reporting is on purpose.** If a report is lost, the file is missing a row and
  the reconciler flags it; that is the reconciler doing its job.
- **The bank enforces its own limits** (422 and 409), as a real acquirer would, so a bug in the
  payments side that over-captures shows up as an error instead of silently settling.
- **One row per authorization.** Agreed with the reconciler thread: `amount` (authorized), `captured_amount`, `refunded_amount` and a `state`. A repeated row is therefore a duplicate fault, and the reconciler joins on `request_id` (which payments core sets to the payment id).
- **Removed** `/admin/settlement/settle`: it existed only to patch the old authorized-amount
  model.

## 3. Concepts used

Settlement file, idempotent request id, reconciliation. See `concepts.md`.

## 4. Code walkthrough

1. `app.py` `capture`/`refund`/`void` all call `run_operation`: check the header, optionally
   fail with 503 (forced with `simulate: "error"` or by the `p_error` dice), then
2. `store.py` `apply_operation`: a known id returns the stored operation (422 if the body
   differs); otherwise it checks the authorization is approved and not voided, applies the
   limit for the kind, and stores an `Operation` with a new `acq_` reference.
3. `Store.settlement_csv` renders one row per approved authorization with its totals and state, then applies any injections.

## 5. What went wrong and how it was fixed

- The void replay returned 422 at first: a void has no amount, the stored operation took the
  authorization's amount, so the "same body" comparison failed. Voids are now compared on kind
  and authorization only. (Caught while writing `test_void_rules`, which replays a void.)

## 6. Check it yourself

```
pytest tests/unit/test_mock_acquirer.py -q
python -m services.mock_acquirer &
curl -s -XPOST localhost:8090/v1/authorize -H 'X-Acquirer-Request-Id: a1' -H 'content-type: application/json' -d '{"amount":10000,"currency":"INR","payment_id":"pay_1"}'
curl -s -XPOST localhost:8090/v1/captures  -H 'X-Acquirer-Request-Id: c1' -H 'content-type: application/json' -d '{"authorization_request_id":"a1","amount":6000}'
curl -s localhost:8090/v1/settlement   # one row: captured_amount 6000, state captured
```

## 7. Interview questions

1. **Why must the settlement file match the ledger, and what did you do when it could not?**
   The bank only settles what was captured; the bank had to be told about captures and refunds.
2. **Why give each capture its own request id instead of reusing the authorize id?** Each
   action must be retryable on its own without being mistaken for another.
3. **Why should the bank refuse over-capture?** It is an independent check on the payments side.
4. **What happens if a capture report is lost?** The file lacks the row; the reconciler reports
   it with the payment id, which is the safety net.
5. **Why keep injections separate from the records?** So the honest file can always be
   rendered again and tests can show each mismatch type is detected.
