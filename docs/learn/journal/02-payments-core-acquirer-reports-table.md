# 02c. Payments core: a table that remembers what to tell the bank

Thread: Payments core. A small migration PR that lands before the code using it. Read
[02b](02-payments-core-reporting-to-the-bank.md) first, then
[ADR 011](../../adr/011-durable-queue-for-reports-to-the-bank.md).

## 1. What was built

One table, `payments.acquirer_reports`. Each row is one thing the bank must be told: a capture,
a refund or a void. Nothing writes to it yet; the next Payments core PR does, and adds the job
that sends the rows.

## 2. Why it was designed this way

Entry 02b ended with a known limit: a report lost to a bank outage or a crash was never sent
again. To survive a crash, the intention to report must be saved in the same commit as the
money change. Everything else follows from that:

- The primary key is the request id the bank sees, so the same action cannot be queued twice.
- A row is open, delivered or rejected. A CHECK stops it being both delivered and rejected.
- A void has no amount and the others must have one, also a CHECK.
- An index covers only open rows (a *partial index*), so finding work stays cheap.

Rejected: retrying longer inside the request, letting the reconciler repair things, and reusing
the Kafka outbox. ADR 011 gives the reasons.

## 3. Concepts used

[Transactional outbox](../concepts.md#transactional-outbox) (the same idea, ending in an HTTP
call), [Partial index](../concepts.md#partial-index),
[Alembic migration](../concepts.md#alembic-migration).

## 4. Code walkthrough

`migrations/versions/0003_acquirer_reports.py` creates the table and two indexes.
`tests/integration/test_acquirer_reports_table.py` proves each guard.

## 5. What went wrong and how it was fixed

The reason for this table is itself the lesson: the first design treated the report as best
effort and relied on the reconciler to notice losses. Noticing is not fixing. After one outage
the same payments would be flagged every night.

## 6. Check it yourself

```bash
TEST_DATABASE_URL=postgresql+asyncpg://user@localhost:5432/empty_db \
  .venv/bin/pytest tests/integration/test_acquirer_reports_table.py -q
```

Expect every test to pass. The test session also runs the downgrade when it ends.

## 7. Interview questions

1. **Why write the report in the same transaction as the capture?** Otherwise a crash between the
   two leaves money moved and no memory that the bank must hear about it.
2. **Why is the request id the primary key?** The database then refuses to queue the same
   action twice, and every retry carries the id the bank deduplicates on.
3. **Why not retry a rejected report?** The bank understood and said no. Repeating the question
   does not change the answer, so a person has to look.
4. **What is a partial index and why use one here?** An index over only the rows matching a
   condition. Open reports are few and delivered ones pile up, so it stays small.
5. **Is this at-least-once or exactly-once?** Sending is at-least-once. The effect at the bank
   is once, because it is idempotent on the id.
