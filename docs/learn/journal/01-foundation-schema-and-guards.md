# 01. Foundation: repo layout, schema and ledger guards

Thread: Foundation (wave 0). Read [`../concepts.md`](../concepts.md) alongside.

## 1. What was built

The empty repository now has the folder layout every later thread works inside, a Docker
Compose file for Postgres, Kafka, Redis, Prometheus and Grafana, shared libraries
(`libs/common`, `libs/events`), and one Alembic migration that creates **every table**.
The migration also installs database triggers that refuse to store an unbalanced ledger
transaction, refuse to change history, and refuse illegal payment status changes. A CI
workflow runs lint, types, tests, an image build and a secret scan.

## 2. Why it was designed this way

- **Rules in the database, not only in Python.** If a later bug posts debit 100 and credit 90,
  Python code that "forgot to check" would silently corrupt the books. A deferred constraint
  trigger makes the commit itself fail. Rejected: Python-only checks (one bug away from lost
  money). See [ADR 001](../../adr/001-one-database-two-schemas-and-db-enforced-invariants.md).
- **Deferred, not immediate.** Entries are inserted one row at a time, and a half-posted
  transaction is unbalanced for a moment. The check therefore runs at commit.
- **Plain SQL in the migration.** The constraints are the design, so they sit in one readable
  file instead of being generated from ORM models. The ORM models are written by the payments
  thread against this schema.
- **Money is `BIGINT` paise.** A test asserts that no column in the schema is `numeric`,
  `real`, `double precision` or `money`. Event schemas use strict integers, so `500.0` and
  `"500"` are rejected.
- **Partial refunds can repeat.** `refunds` has no unique constraint on `payment_id`;
  a payment in `partially_refunded` can take more refunds, up to the captured amount, which a
  deferred trigger checks at commit as a backstop to the application's row lock.
- **Outbox has a `seq` column.** ULIDs from different processes are not guaranteed to be
  commit-ordered. Two transactions on one payment are serialised by the payment row lock, so
  for one payment `seq` order is commit order, and the relay publishes in `seq` order.
- **One `webhook_secret_encrypted` column** holds a Fernet token, so the secret is never
  stored in plain text. The key comes from the environment, never from git.
- **No `uv` / lockfile.** The spec lists pip-compatible tooling only; adding another tool needs
  Mukul's approval, so dependencies are in `pyproject.toml` with lower bounds.
- **Not done here on purpose:** service code, SQLAlchemy models, `libs/ledger` (payments
  thread), metrics and tracing helpers (observability thread owns `libs/common/telemetry`),
  `docker-compose.prod.yml` and Terraform (cloud thread).

## 3. Concepts used

[Double-entry ledger](../concepts.md#double-entry-ledger),
[deferred constraint trigger](../concepts.md#deferred-constraint-trigger),
[append-only table](../concepts.md#append-only-table),
[state machine guard](../concepts.md#payment-state-machine),
[integer money (paise)](../concepts.md#integer-money-paise),
[ULID](../concepts.md#ulid-prefixed-ids),
[optimistic locking](../concepts.md#optimistic-locking),
[outbox table](../concepts.md#transactional-outbox),
[Alembic migration](../concepts.md#alembic-migration),
[Testcontainers](../concepts.md#testcontainers),
[log redaction](../concepts.md#log-redaction).

## 4. Code walkthrough

Follow what happens when something later posts money:

1. `migrations/versions/0001_initial_schema.py`: read top to bottom. Tables first, then
   `check_payment_transition` (legal status changes), `check_refund_total`, then
   `check_ledger_balanced` and the two `CONSTRAINT TRIGGER ... DEFERRABLE INITIALLY DEFERRED`
   statements that call it, then `forbid_change` attached to the append-only tables.
2. `migrations/env.py`: runs Alembic with an async engine. The URL comes from
   `LEDGERPAY_DATABASE_URL`.
3. `libs/common/ids.py`: `new_id("payment")` returns `pay_<ULID>`.
4. `libs/events/schemas.py`: `build_event` makes an `EventEnvelope`; `parse_event` validates
   one. `libs/events/topics.py` has the topic names and partition counts.
5. `libs/common/logging.py`: JSON logs, and a processor that replaces secret-looking fields
   with `[REDACTED]`.
6. `scripts/seed.py`: platform ledger accounts and two dev merchants (fixed, public dev keys).
7. `tests/integration/test_schema.py`: one test per guard. `tests/integration/conftest.py`
   starts a real Postgres.

## 5. What went wrong and how it was fixed

Honest account of this run:

- **Alembic and asyncpg only run one SQL command per call.** The migration is one big
  multi-statement script. SQLAlchemy's asyncpg adapter prepares each statement, which allows
  one command. Fix: `_run_script` in the migration hands the script to the raw asyncpg
  connection, which uses the simple query protocol. The migration test (up, then down at
  teardown) proves it works.
- **Style and type checks failed on the first pass.** Ruff rejected long SQL lines (the SQL is
  deliberately kept readable, so line-length rules are relaxed for tests, scripts and
  migrations only), and mypy rejected a `typed_data` return type. Both were fixed before
  the first commit.
- **The secret scanner caught me.** I first put a "throwaway" Fernet key straight into
  `docker-compose.yml`. gitleaks (rule `generic-api-key`) failed CI on it. Even a fake key in
  git trains people to commit real ones, so the key is now generated per machine into an
  ignored `.env` by `make up` (`scripts/gen_env.py`), and compose refuses to start without it.
  Because the history is scanned too, the commit was rewritten to remove it.
- **Not verified here:** the Docker Compose stack was checked with `docker compose config`
  only; this build environment had no Docker daemon, so containers were not started. The
  schema tests ran against a locally installed PostgreSQL 16 instead of Testcontainers;
  CI runs them with Testcontainers. If `make up` misbehaves on your machine, start with the
  Kafka healthcheck in `infra/docker-compose.yml`.

## 6. Check it yourself

```bash
make install                      # creates .venv
make up                           # needs Docker: starts the stack, migrates, seeds
make test                         # unit + integration (Testcontainers starts postgres:16)
```

Without Docker, point the tests at any empty Postgres 16 database:

```bash
TEST_DATABASE_URL=postgresql+asyncpg://user@localhost:5432/scratch .venv/bin/pytest
```

Expected: all tests pass. Poke the guards by hand after `make up`:

```sql
-- in psql: this INSERT works, the COMMIT fails with "unbalanced ledger transaction"
BEGIN;
INSERT INTO payments.ledger_transactions (id, kind) VALUES ('ltx_demo', 'capture');
COMMIT;
```

## 7. Interview questions

1. **How do you guarantee a double-entry ledger never goes out of balance?** Every entry
   insert fires a deferred constraint trigger that sums debits and credits per transaction at
   commit and aborts if they differ or there are fewer than two entries. Application checks
   come first, but the database is the final guard.
2. **Why a *deferred* constraint?** Entries arrive one row at a time, so a transaction is
   briefly unbalanced; deferring runs the check when the transaction commits.
3. **Why store money as integer paise?** Binary floats cannot represent most decimal amounts
   exactly, so errors accumulate; integers add exactly.
4. **How do you make a table append-only?** `BEFORE UPDATE OR DELETE` trigger that raises.
   Corrections are new reversing rows. (A privileged role could still drop the trigger, which
   is why roles are tightened in stage 4.)
5. **Why an outbox `seq` instead of sorting by time or ULID?** Clocks and processes disagree;
   an identity column gives a single total order, and the row lock on the payment makes it
   match commit order for one payment.
