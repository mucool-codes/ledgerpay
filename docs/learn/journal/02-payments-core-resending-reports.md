# 02d. Payments core: never losing a report to the bank

Thread: Payments core. Read [02b](02-payments-core-reporting-to-the-bank.md) and
[02c](02-payments-core-acquirer-reports-table.md) first. The decision is
[ADR 011](../../adr/011-durable-queue-for-reports-to-the-bank.md).

## 1. What was built

Every capture, refund and void now saves a report for the bank in the same commit as the money
change. The request still tries to send it at once. A background job in the payments API sends
whatever is left over from a bank outage, an open circuit breaker or a crash. This PR also
fixes a bug that could make the API hang on shutdown.

## 2. Why it was designed this way

- **Try now, then fall back to the job.** In the normal case the bank hears within the request.
  The job is only for what went wrong.
- **Claiming is a lease.** To take a row, a sender moves its `next_attempt_at` forward. If the
  sender dies, that time passes and the row is due again. The wait starts at 15 seconds and
  doubles up to 60. It is longer than the slowest call (3 seconds, twice), so a call still in
  flight is not repeated.
- **A refund waits for its capture.** The bank refuses to refund money it has not seen captured,
  so a refund is not claimable while its payment's capture report is still open.
- **Stop at the first sign of an outage.** The job does not push a whole backlog at a dead bank.
- **No database transaction during the call**, so a slow bank holds no locks.
- **It runs inside the API process**, like the timeout resolver, so there is no new service to
  deploy. Several API instances can run it together, because `FOR UPDATE SKIP LOCKED` gives each
  row to one of them.

## 3. Concepts used

[Best-effort report after commit](../concepts.md#best-effort-report-after-commit),
[Lease](../concepts.md#lease-claim-with-an-expiry),
[Transactional outbox](../concepts.md#transactional-outbox),
[Idempotency key](../concepts.md#idempotency-key),
[Partial index](../concepts.md#partial-index).

## 4. Code walkthrough

1. `services/payments.py`: capture, void and refund call `ReportSender.enqueue` inside their
   transaction, and `send_now` after it commits.
2. `services/reports.py`: `_send_one` claims a row, calls the bank, then marks the row delivered or
   rejected, or leaves it open. `send_now` does this for one report and never raises, because the
   money has already moved. `send_due` repeats it until nothing is due or the bank is down.
3. `repositories/reports.py`: the SQL. `_CLAIM` is the statement to read.
4. `main.py`: starts the job, and cancels it on shutdown.

## 5. What went wrong and how it was fixed

- **Shutdown could hang.** The timeout resolver, written earlier in this thread, slept inside
  `suppress(CancelledError)`. Cancelling it during the sleep only woke it up, and it carried on
  while shutdown waited for it. A new test (`test_background_jobs.py`) hung on the old code and
  passes now that nothing catches the cancellation.
- **The crash test first failed for its own reasons.** It simulated a crash by raising
  `CancelledError` inside the request, which the web framework turned into a different error. The
  test now skips the send, which leaves the same thing behind: a committed capture and a
  report nobody sent.

## 6. Check it yourself

```bash
.venv/bin/pytest tests/unit/test_background_jobs.py -q
TEST_DATABASE_URL=postgresql+asyncpg://user@localhost:5432/empty_db \
  .venv/bin/pytest tests/integration/payments_api/test_report_resend.py -q
```

Expect every test to pass. The last one is the one to read: it runs random operations against the real
mock bank over a line that loses some requests and some answers, checks that the settlement file is
wrong, runs the job once, and checks that the file matches our payments exactly.

To see reports the bank refused, which need a person:
`SELECT * FROM payments.acquirer_reports WHERE rejected_at IS NOT NULL;`

## 7. Interview questions

1. **The API dies right after committing a capture. How does the bank find out?** The report was
   saved in the same commit. After a restart, or on another instance, the job finds it due and
   sends it.
2. **The bank processed a report but the answer was lost. What happens on the retry?** The same
   request id is sent again and the bank returns its first answer without counting it twice.
3. **How do several workers share one queue table?** `FOR UPDATE SKIP LOCKED` gives each a different
   row, and the lease stops others taking it while the call is in progress.
4. **Why must a refund report wait for the capture report?** The bank would refuse it, and a refusal
   is final, so sending in the wrong order would lose the refund.
5. **Why did catching `CancelledError` break shutdown?** Cancellation in asyncio is delivered as an
   exception. Swallow it and the task keeps running, while whoever cancelled it waits forever.
