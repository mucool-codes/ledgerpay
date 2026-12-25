# Reconciler

A read-only job that proves the books agree with reality. Never writes to the database.

```
python -m services.reconciler run [--settlement-url U | --settlement-file F | --no-settlement]
                                  [--grace-seconds 60] [--report out.json] [--database-url URL]
python -m services.reconciler nightly --at 02:00 [--report DIR]   # one report file per day
```

Exit code: **0** zero mismatches, **1** mismatches found (JSON report on stdout), **2** it could
not run (database or settlement file unreachable or unreadable). It never passes quietly when
it could not look.

## What it checks

Ledger against payments (all in one `REPEATABLE READ` snapshot):

| Kind | Meaning |
| --- | --- |
| `unbalanced_transaction`, `ledger_out_of_balance` | debits differ from credits, per transaction or overall |
| `capture_ledger_mismatch`, `duplicate_capture` | `captured_amount` is not what the ledger captured, or two captures posted |
| `refund_ledger_mismatch`, `refund_table_mismatch` | `refunded_amount` differs from the ledger's refunds or the `refunds` table |
| `merchant_balance_mismatch`, `fee_mismatch` | net merchant payable or fee revenue differs from `docs/ledger.md` |
| `wrong_merchant_account` | entries of a payment hit another merchant's account |
| `state_inconsistent`, `status_history_mismatch` | status disagrees with the amounts, or no history row ends in it |

Payments against the acquirer's settlement file (`GET /v1/settlement`; format in
`settlement.py`): `settlement_missing`, `settlement_duplicate`, `settlement_wrong_amount`,
`settlement_state_mismatch`, `settlement_unknown_payment`, `settlement_unexpected_row`,
`settlement_ref_mismatch`, `settlement_merchant_mismatch`, `settlement_currency_mismatch`,
`settlement_bad_row`.

Every mismatch carries the payment id. Payments touched in the last `--grace-seconds` are left
out of the settlement comparison (the file may be older than them) and counted in
`payments_skipped_recent`; use `--grace-seconds 0` after a load test has finished.
