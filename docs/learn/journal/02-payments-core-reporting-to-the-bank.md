# 02 (part 2). Payments core: telling the bank what moved

Follow-up to [02: payments core](02-payments-core-api-ledger-idempotency.md). Read
[`../concepts.md`](../concepts.md) alongside.

## 1. What was built

After a capture, refund or void commits, payments-api now reports it to the mock acquirer
(`POST /v1/captures`, `/v1/refunds`, `/v1/voids`). The authorize call also sends `payment_id`
and `merchant_id`. The bank's settlement file therefore shows the money that really moved,
including partial captures and partial refunds.

## 2. Why it was designed this way

- The reconciler compares our ledger with the bank's settlement file. Before this change the
  file listed only the authorized amount, so every partial capture would have looked like a
  mismatch.
- **After commit, best effort.** The report happens after our transaction, never inside it, so a
  bank outage cannot undo a capture. A lost report is logged and shows up as a real mismatch
  for the reconciler, which is the honest outcome. Rejected: reporting inside the transaction
  (holds locks during a network call) and a retry queue (more moving parts than the spec asks
  for).
- **Ids derived from our own ids**: `cap_<payment>`, `rep_<refund>`, `void_<payment>`. A retry
  reuses the id and the bank is idempotent on it. An idempotent API replay does not report
  again.

- **Through the circuit breaker.** Reports go through the same `GuardedAcquirer` as authorize.
  A refusal (404, 409, 422) counts as a success for the breaker, because the bank did answer.

Known limit: nothing re-sends a report after the attempts inside one call are used up. While the
breaker is open, reports are dropped at once and logged. A lost capture report also makes
the bank refuse the later refund report. All of these surface as reconciler mismatches.

## 3. Concepts used

[Best-effort report after commit](../concepts.md#best-effort-report-after-commit),
[Idempotency key](../concepts.md#idempotency-key).

## 4. Code walkthrough

`PaymentService.capture`, `void` and `refund` in `services/payments_api/services/payments.py`
call `_report` once their idempotent transaction has returned a fresh (not replayed) result.
`_report` calls `Acquirer.report`, implemented by `HttpAcquirer.report` in `acquirer.py`
(retries on timeout or 5xx with the same id; a 404, 409 or 422 is final and raises
`AcquirerRejected`).

## 5. What went wrong and how it was fixed

- The first push of this PR modified the existing journal entry instead of adding a new file, and
  the `learning-log` CI check, which requires a new `docs/learn/journal/NN-*.md` file, failed.
  The addendum moved into this file.
- My local Postgres had stopped between runs, which made the first full test run show many
  connection errors. Restarting it and running again showed the real result.

- When the circuit breaker landed, it treated any exception other than "bank unavailable" as
  "no result", so a refused report used as the half-open probe would not have closed the
  breaker. A refusal now counts as an answer, with a test in `test_circuit_breaker.py`.

## 6. Check it yourself

```bash
.venv/bin/pytest tests/unit/test_acquirer_client.py tests/unit/test_acquirer_contract.py -q
TEST_DATABASE_URL=postgresql+asyncpg://user@localhost:5432/empty_db \
  .venv/bin/pytest tests/integration/payments_api/test_acquirer_reports.py -q
```

`test_acquirer_contract.py` runs our client against the real mock acquirer app, from authorize to
the settlement file. Expect every test to pass.

## 7. Interview questions

1. **Why report to the bank after the commit and not inside the transaction?** A network call
   inside a transaction holds locks and ties our commit to the bank's availability.
2. **What if the report is lost?** The bank's settlement file will disagree with our ledger and
   the reconciler reports it with the payment id.
3. **Why derive the request id from the payment or refund id?** So a retry sends the same id
   and the bank can recognise it as the same action.
4. **Does an idempotent replay report again?** No: the report only follows a fresh result.
5. **Why does a 409 from the bank not get retried?** It is a decision, not a transient failure;
   retrying cannot change it.
