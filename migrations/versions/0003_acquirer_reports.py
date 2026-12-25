"""A durable to-do list of what the bank must still be told.

Revision ID: 0003
Revises: 0002

Each capture, refund and void writes one row here in the same transaction as the money change,
so a crash, a dead bank or an open circuit breaker can delay a report but never lose it
(ADR 011). ``id`` is the acquirer request id, so every retry of a row reuses it and the
bank never counts it twice.
"""

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

STATEMENTS = [
    """
    CREATE TABLE payments.acquirer_reports (
        id              TEXT PRIMARY KEY CHECK (length(id) BETWEEN 1 AND 255),
        seq             BIGINT GENERATED ALWAYS AS IDENTITY,
        payment_id      TEXT NOT NULL REFERENCES payments.payments (id),
        kind            TEXT NOT NULL CHECK (kind IN ('capture', 'refund', 'void')),
        amount          BIGINT CHECK (amount > 0),
        attempts        INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
        next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        last_error      TEXT,
        created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
        delivered_at    TIMESTAMPTZ,  -- the bank accepted it
        rejected_at     TIMESTAMPTZ,  -- the bank refused it (404, 409, 422): a person must look
        CONSTRAINT amount_unless_void CHECK ((kind = 'void') = (amount IS NULL)),
        CONSTRAINT one_outcome CHECK (delivered_at IS NULL OR rejected_at IS NULL)
    )
    """,
    # Open rows only, so the job's query stays small however much history there is.
    """
    CREATE INDEX acquirer_reports_due_idx ON payments.acquirer_reports (next_attempt_at)
        WHERE delivered_at IS NULL AND rejected_at IS NULL
    """,
    "CREATE INDEX acquirer_reports_payment_idx ON payments.acquirer_reports (payment_id)",
]


def upgrade() -> None:
    for statement in STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    op.execute("DROP TABLE payments.acquirer_reports")
