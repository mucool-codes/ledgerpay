# ADR 001: One database, a schema per owner, and invariants enforced by the database

Status: accepted (Foundation thread)

## Context

The spec asks for one PostgreSQL database shared by the services, with a schema per service,
and for money rules ("entries balance", "never updated", "refunds never exceed captured") that
must hold even if application code has a bug.

## Options considered

1. A schema per service (`payments_api`, `outbox_relay`, `webhook_dispatcher`, ...).
2. Two schemas by *who writes in one transaction*: `payments` and `webhooks`.
3. Enforce rules only in Python.

## Decision

Option 2, plus database-level enforcement.

- `payments` holds merchants, keys, payments, refunds, idempotency keys, the ledger and the
  outbox. The outbox must be written in the same transaction as the change it describes, and
  a transaction cannot span two databases but can span schemas; keeping them together is the
  simplest correct layout. The relay only reads the outbox and sets `published_at`.
- `webhooks` holds the dispatcher's delivery log, which only it writes.
- The reconciler reads `payments`; it has no tables of its own yet.
- Invariants live in the database as constraint triggers and CHECKs (balanced ledger,
  append-only tables, legal payment transitions, refunds <= captured). The Python code checks
  the same rules first for good error messages, but the database is the last line of defence.

## Consequences

- A bug in a later service cannot silently unbalance the books; it gets an error at commit.
- Triggers cost a little write latency. The load tests (proof thread) will show the real cost.
- Migrations are plain SQL so the rules are visible in one file.
- Roles per schema are not set up yet; every service uses one database user locally. Splitting
  roles is a hardening item (stage 4).
