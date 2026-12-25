# Concepts

Each concept: what it is in plain words, where it is in this code, and the usual interview
question. Every thread adds to this file. Entries are alphabetical within their thread's
section.

## Foundation

### Alembic migration
A numbered script that moves the database schema forward (and back). The database remembers
which number it is at, so every environment ends up with the same tables.
*Here:* `migrations/versions/0001_initial_schema.py`, run by `alembic upgrade head`.
*Interview:* "How do you change a production schema safely?" Small forward migrations, tested
up and down, applied before the new code that needs them.

### Append-only table
A table where rows can be added but never changed or removed. Mistakes are fixed by adding a
new correcting row, so the history is trustworthy.
*Here:* `ledger_entries`, `ledger_transactions`, `payment_events`, guarded by the
`forbid_change` trigger.
*Interview:* "How do you build an audit trail?" Append-only table plus a trigger or revoked
UPDATE/DELETE rights.

### Deferred constraint trigger
A database rule that is checked when the transaction **commits**, not when each row is
written. Needed when several rows only make sense together.
*Here:* `ledger_entries_balanced` in migration 0001: at commit, debits must equal credits and
there must be at least two entries. Same idea for `refunds_total_guard`.
*Interview:* "Why not check balance in application code?" A bug or a second writer can skip
it; the database cannot be skipped.

### Double-entry ledger
Every movement of money is recorded as equal debits and credits across accounts, so money
never appears or vanishes: it only moves. Example from the spec: capture of Rs 500 with a 2%
fee debits `customer_funds_receivable` 50,000 paise and credits `merchant_payable` 49,000 and
`gateway_fee_revenue` 1,000.
*Here:* tables `ledger_accounts`, `ledger_transactions`, `ledger_entries`; test
`test_balanced_transaction_commits`.
*Interview:* "What is double-entry bookkeeping and why use it in a payment system?"

### Integer money (paise)
Store money as a whole number of the smallest unit (1 rupee = 100 paise) in a `BIGINT`.
*Here:* every `amount` column; `Paise` type in `libs/events/schemas.py` rejects floats and
strings; test `test_money_columns_are_bigint_everywhere`.
*Interview:* "Why not float or decimal for money?"

### Log redaction
Logging code removes values stored under secret-looking names (`api_key`, `secret`,
`authorization`, ...) before the line is written, so a careless log call cannot leak.
*Here:* `redact_secrets` in `libs/common/logging.py`; test in `tests/unit/test_common.py`.
*Interview:* "How do you keep secrets out of logs?"

### Optimistic locking
Each row has a `version`. An update says "change this row only if the version is still N" and
bumps it; if someone else got there first, zero rows change and you retry or fail.
*Here:* `payments.version` (the column exists now; the payments thread uses it).
*Interview:* "Optimistic vs pessimistic locking?"

### Payment state machine
A fixed list of allowed status changes. Anything else is rejected.
*Here:* `check_payment_transition` trigger (last line of defence) in migration 0001; the
payments thread adds the application-level machine returning HTTP 409.
*Interview:* "How do you stop illegal state changes?"

### Schema per owner
One PostgreSQL database, several schemas (namespaces). Here `payments` (money and outbox)
and `webhooks` (delivery log). See ADR 001.

### Testcontainers
A test library that starts real services (here PostgreSQL 16) in throwaway Docker containers,
so tests run against the real thing, not a fake.
*Here:* `tests/integration/conftest.py` (set `TEST_DATABASE_URL` to skip Docker).
*Interview:* "Why not mock the database in tests?"

### Transactional outbox
Instead of writing to the database and then calling Kafka (which can fail between the two),
write the event into an `outbox` table in the **same transaction** as the change. A separate
relay publishes outbox rows later. Duplicates are possible, so consumers must be idempotent.
*Here:* table `payments.outbox`, with `seq` for ordering and a partial index on unpublished
rows. The relay itself arrives with the Events thread.
*Interview:* "How do you avoid the dual-write problem?"

### ULID (prefixed IDs)
A 26-character ID made of a millisecond timestamp plus randomness, so IDs sort by creation
time. Ledgerpay prefixes it with the kind: `pay_`, `mer_`, `ref_`.
*Here:* `libs/common/ids.py`; the database checks the prefix with `CHECK (id LIKE 'pay\_%')`.
*Interview:* "UUID vs auto-increment vs ULID?"
