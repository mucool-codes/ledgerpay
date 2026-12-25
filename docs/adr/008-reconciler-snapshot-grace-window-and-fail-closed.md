# ADR 008: The reconciler reads one snapshot, skips very recent payments, and fails closed

Status: accepted (Reconciler thread)

## Context

The reconciler compares three views of the same money: the payments table, the ledger entries
and the acquirer's settlement file. Two things make that hard on a live system:

1. Money keeps moving while the job runs. If it reads the payments table, then a payment is
   captured, then it reads the ledger, the two disagree for a moment and the job cries wolf.
2. The settlement file is a picture taken at one time. A payment authorized a second after the
   file was cut is not in it, and that is not an error.

A reconciler that cries wolf gets ignored, and one that can silently skip its checks is worse
than none, so both matter as much as the checks themselves.

## Options considered

1. **Run only when the system is quiet** (maintenance window). Simple, but the spec's check
   "zero mismatches after a load test" and a nightly job must work without stopping the API.
2. **Lock the tables while reading.** Correct, but a long read would block every payment.
3. **One `REPEATABLE READ` read-only transaction for all database reads**, the settlement file
   fetched before it, and a grace window for payments changed very recently.
4. **Retry mismatches a few minutes later** and only report ones that persist. More moving
   parts, and hides slow-burning problems for minutes.

## Decision

Option 3.

- All SQL reads happen in one `REPEATABLE READ`, `READ ONLY` transaction. Postgres gives every
  statement in it the same snapshot, so the payments table and the ledger always agree with
  each other, and the job takes no locks that could slow a payment. (ADR 003 chose
  `READ COMMITTED` for *writes*; that is a different need.)
- The settlement file is fetched **before** the snapshot, so the file is never newer than the
  database. Payments whose `updated_at` is within `--grace-seconds` (default 60) of the run are
  left out of the *settlement* comparison and are counted in the report as
  `payments_skipped_recent`. They are still checked against the ledger. The cutoff uses the
  database clock, the clock that stamps `updated_at`. After a load test has finished, run with
  `--grace-seconds 0` so nothing is skipped.
- **Fail closed.** If the database or the settlement file cannot be read, or lacks required
  columns, the command exits 2 and says so. Exit 0 only ever means "I looked, and found
  nothing". `--no-settlement` is an explicit choice and shows as `settlement_checked: false`.
- Expected ledger amounts are computed with the same `libs/ledger` rounding functions the API
  uses, and a Hypothesis test proves the closed form equals leg-by-leg posting.
- The job only reads. It never fixes anything, because a correction is a new reversing
  ledger transaction (ledger rule 2) and deciding on it is a human's job.

## Consequences

- Nothing can be hidden in the grace window for long: it is counted, and the nightly run looks
  at yesterday's payments.
- A payment that is slow to resolve (acquirer timeout, still `created`) is not a mismatch until
  it is old enough, which matches what the resolver is for.
- No report table is stored in the database (that would need a migration owned by another
  thread). The nightly job writes one JSON file per day when given `--report DIR`, and logs the
  first 50 mismatches. Storing history in the database is a good follow-up.
