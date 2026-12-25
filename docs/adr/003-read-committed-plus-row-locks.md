# ADR 003: READ COMMITTED plus explicit row locks, not SERIALIZABLE

Status: accepted (Payments core thread)

## Context

Capture, void and refund change a payment and post ledger entries. Two requests for the same
payment can arrive together (a client double-clicks, two services retry). The classic bug is
"check then write": both read "0 refunded so far", both pass "not more than captured", both
write. The spec asks us to pick an isolation level, document why, and show the race it
prevents (spec "Concurrency rules").

## Options considered

1. **SERIALIZABLE for every money transaction.** PostgreSQL detects dangerous interleavings
   and aborts one transaction with a serialization failure. Correct, but every caller must
   retry on failure, aborts grow under contention (100 refunds on one payment would mostly
   abort and retry), and the abort rate is hard to predict.
2. **REPEATABLE READ.** Stops lost updates on a row it already read (the second writer fails),
   but still needs retry loops and still allows write skew across rows.
3. **READ COMMITTED (the Postgres default) plus `SELECT ... FOR UPDATE` on the payment row.**
   The second request simply waits for the first to commit, then reads the new numbers and
   decides. No retry loop, deterministic outcome, and the lock is held only for one short
   transaction.

## Decision

Option 3. Every capture, void and refund starts by loading the payment with `FOR UPDATE`
(`PaymentService._locked`). All the checks and writes then run against a row nobody else can
change. Defence in depth, each layer catching what the one above missed:

- the **state machine** (application) rejects illegal moves with 409,
- the **row lock** serialises writers of one payment,
- the **version column** (SQLAlchemy `version_id_col`) turns any unlocked write into a
  `StaleDataError` instead of a lost update,
- the **deferred triggers** from migration 0001 refuse unbalanced ledger transactions and
  refunds above the captured amount at commit.

Ledger balances are computed from entries, there is no cached balance column, and entries are
insert-only. The spec's "lock ledger rows in a fixed order by account id" therefore has
nothing to lock; the code still inserts entries sorted by account id so that if a cached
balance is ever added, the order is already fixed.

## Consequences

- Operations on different payments never wait for each other.
- Operations on one payment run one at a time, which is the point.
- `tests/integration/payments_api/test_concurrency.py` proves 100 parallel refunds on one
  payment succeed for exactly the amount captured, and `test_the_race_the_row_lock_prevents`
  runs the same logic without the lock to show the lost update it prevents.
- A long wait is possible if someone holds a payment lock for a long time, so no network call
  is ever made while holding one (see ADR 004).
