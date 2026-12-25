# 08. Reconciler: does the money add up?

Thread: Reconciler (wave 2, spec stage 6). Read [`../concepts.md`](../concepts.md) (section
"Reconciler") alongside, and [`../../ledger.md`](../../ledger.md) for the posting rules this job
re-checks. Decision record: [ADR 008](../../adr/008-reconciler-snapshot-grace-window-and-fail-closed.md).

## 1. What was built

`services/reconciler` is a read-only job that answers one question: do our books agree with
reality? It checks every payment against its ledger entries, its refunds and its audit history,
then checks our payments against the bank's settlement file. It prints a JSON report and exits
0 (no mismatches), 1 (mismatches, each with the payment id) or 2 (it could not look). It runs
once on demand (`run`, for example after a load test) or every night at 02:00 UTC (`nightly`).

## 2. Why it was designed this way

- **Why have it at all, when the database already refuses unbalanced ledger entries?** The
  database guards stop *bad writes*. The reconciler catches what slips past guards: a trigger
  disabled for a bulk fix, a bug that posts the right shape with the wrong number, a capture
  the ledger never got, or a bank that disagrees with us. Two independent records of one fact
  (our ledger, the bank's file) are what bookkeeping calls reconciliation.
- **Pure judging, separate reading.** `ledger_checks.py` reads rows into plain objects
  (`PaymentFacts`) and one pure function judges them, so each rule is a unit test with no
  database. Rejected: one big SQL query that reports problems, which is harder to test and to
  read.
- **Expected numbers come from the posting rules**, not from re-deriving them: a payment of
  captured `C` and refunded `R` must net `C - fee(C) - (R - fee_back)` to the merchant and
  `fee - fee_back` to fee revenue (`docs/ledger.md`). A Hypothesis test checks this closed form
  equals the sum of the legs the API really posts for random refund sequences.
- **One consistent snapshot, a grace window, and failing closed** are explained in ADR 008.
- **Join on `request_id`.** Payments core uses the payment id as the acquirer request id, so
  `request_id` is always present, while `payment_id` is an optional field the bank only echoes.
  The parser falls back to `payment_id` when `request_id` is empty.
- **The CSV format was agreed with the mock acquirer thread** (message exchange, before
  either of us built): the old columns stay, `amount` is the authorized amount, and three
  columns are added at the end: `captured_amount`, `refunded_amount`, `state`. Without them
  the file is "legacy" and the reconciler only compares `amount` (accepting the authorized or
  the captured figure), which let this job be built before the
  new columns existed. The file on main now has them.
- **Declined payments have no row, and that is correct.** A row is expected only for
  payments the bank approved: authorized, captured, partially or fully refunded, or voided.
- **Not done here:** fixing anything, storing reports in a table (needs a migration, which
  belongs to its own PR), and the "zero mismatches after a load test" result itself, which
  needs the load tests from the Proof thread. The command is built so that step is one line.

## 3. Concepts used

Reconciliation, settlement file, consistent snapshot (REPEATABLE READ), grace window, fail
closed, exit code as a contract, double-entry invariants. All in [`../concepts.md`](../concepts.md).

## 4. Code walkthrough

Following one `python -m services.reconciler run`:

1. `__main__.py` `main`: parses flags, sends logs to stderr so stdout is only the JSON
   report, and picks a settlement source (`http_loader` for `GET /v1/settlement`,
   `file_loader` for a CSV, or none).
2. `job.py` `run_reconciliation`: asks the database for the cutoff time (now minus the grace
   window), fetches the settlement file, then opens one `REPEATABLE READ` read-only
   transaction.
3. Inside it, `ledger_checks.py`: `load_payment_facts` (one SQL query joining payments to their
   ledger totals, refunds and history), `load_unbalanced_transactions`, `load_ledger_totals`.
4. `check_payment` judges each payment: capture amount and count, refund amount against both
   the ledger and the refunds table, net merchant and fee from `expected_net`, entries on the
   wrong merchant account, status against amounts, and a history row for the current status.
5. `settlement.py` `parse_settlement` reads the CSV (a bad row becomes a mismatch, a missing
   required column is an error) and `compare_settlement` finds missing, duplicate, wrong
   amount, wrong state, unknown and unexpected rows.
6. Back in `main`: the report is printed, optionally saved, and the exit code is set.

## 5. What went wrong and how it was fixed

- **Tests that saw each other's payments.** The reconciler looks at every payment in the
  database, but the shared test database already held other tests' payments, so a clean
  system "failed". Each reconciler test now gets its own empty database built from the
  migrations.
- **`asyncio.run() cannot be called from a running event loop`.** The migration runner starts
  its own event loop, which cannot happen inside an async fixture. The fixture runs it in a
  separate thread.
- **The JSON report was mixed with log lines.** The shared logging setup writes to stdout, so
  a script reading the report got both. `main` now sends logs to stderr, and a test pins that
  stdout parses as JSON.
- **Corrupting the books on purpose is deliberately hard.** Ledger entries cannot be updated or
  deleted, and unbalanced ones cannot commit. To test the reconciler the tests switch off
  triggers for one transaction (`session_replication_role = replica`, which needs superuser).
  That is itself the lesson: only someone who can do that can create the problems this job
  exists to find.
- **The real settlement file disagreed with us, and it was right.** When the bank's new file
  arrived, tests that expected zero mismatches failed with `settlement_wrong_amount`: payments
  core captured money but never told the bank. The tests used a temporary stand-in that told
  the bank, until payments core did it itself (journal
  [02b](02-payments-core-reporting-to-the-bank.md)). The stand-in is gone: the tests now run
  the real API, through the circuit breaker, against the real mock bank.
- **Known limit: a lost report stays a mismatch.** Payments core tells the bank after its own
  commit, and a report that fails all its retries is not sent again. The reconciler then flags
  that payment every night, which is correct, until the bank is told.
  `test_a_lost_report_to_the_bank_is_reported` pins this.
- **Docker was not available in the build environment**, so the Compose service block was
  checked with `docker compose config` and the tests ran against a local PostgreSQL 16, but
  the container itself was not started here. The Compose health CI job starts it on every PR.

## 6. Check it yourself

```
pip install -e '.[dev]'
pytest tests/unit/test_reconciler.py -q            # pure rules; all pass
pytest tests/integration/reconciler -q             # needs Docker (Testcontainers) or TEST_DATABASE_URL
# against a running stack (make up):
docker compose --env-file .env -f infra/docker-compose.yml run --rm reconciler \
    python -m services.reconciler run --grace-seconds 0
echo $?     # 0 = zero mismatches, 1 = mismatches, 2 = could not run
```

To see it catch something: run the mock bank, create and capture a payment, then
`curl -XPOST localhost:8090/admin/settlement/inject -H 'content-type: application/json' -d '{"kind":"missing","request_id":"<pay_id>"}'`
and run the reconciler again. It exits 1 and the report names the payment id with kind
`settlement_missing`.

## 7. Interview questions

1. **The database already enforces balanced entries. Why a reconciler?** Constraints stop bad
   writes; they cannot see a capture that was never posted, a number that is wrong but
   balanced, or a bank that disagrees. Reconciliation compares independent records.
2. **How do you reconcile while payments keep arriving?** Read everything in one snapshot
   transaction so the tables agree with each other, fetch the external file first so it is
   never newer than the database, and skip very recent items (and count them).
3. **What should the job do when it cannot reach the bank's file?** Fail loudly with its own
   exit code. Reporting "no mismatches" because nothing was checked is the worst outcome.
4. **A mismatch is found. Does the reconciler fix it?** No. It reports. A fix is a new
   reversing ledger transaction, because entries are never edited, and a person decides.
5. **How do you know your expected fee numbers are right?** They come from the same rounding
   functions the API uses, and a property test shows the closed form equals leg-by-leg posting
   for random refund sequences.
