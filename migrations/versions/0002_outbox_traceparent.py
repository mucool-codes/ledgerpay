"""Outbox rows carry the W3C trace context of the request that wrote them.

Revision ID: 0002
Revises: 0001

The payments API writes an outbox row in the same transaction as the money change. A relay
picks it up later, in another process, and a dispatcher later still. Nothing connects those
three steps except the row itself, so the row stores the ``traceparent`` string (the standard
``00-<trace id>-<span id>-<flags>`` form) and the next step continues the same trace from it.
NULL means "written without tracing", which is also what every row before this migration has.
"""

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE payments.outbox ADD COLUMN traceparent TEXT")


def downgrade() -> None:
    op.execute("ALTER TABLE payments.outbox DROP COLUMN traceparent")
