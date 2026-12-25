"""SQL for payments.acquirer_reports, the queue of what the bank must still be told."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

ReportKind = Literal["capture", "refund", "void"]


@dataclass(frozen=True)
class Report:
    id: str  # the acquirer request id
    kind: ReportKind
    payment_id: str
    merchant_id: str
    amount: int | None

    def body(self) -> dict[str, Any]:
        """The JSON the bank expects. The authorize request id is the payment id."""
        if self.kind == "void":
            return {"authorization_request_id": self.payment_id}
        return {
            "authorization_request_id": self.payment_id,
            "amount": self.amount,
            "payment_id": self.payment_id,
            "merchant_id": self.merchant_id,
        }


async def enqueue(
    session: AsyncSession,
    report_id: str,
    kind: ReportKind,
    payment_id: str,
    amount: int | None,
    first_retry_seconds: float,
) -> None:
    """Called inside the transaction that moves the money. The request itself sends the report
    right after commit; the job only looks at it once ``first_retry_seconds`` have passed."""
    await session.execute(
        text(
            "INSERT INTO payments.acquirer_reports (id, payment_id, kind, amount, next_attempt_at)"
            " VALUES (:id, :p, :k, :a, now() + make_interval(secs => :s))"
        ),
        {"id": report_id, "p": payment_id, "k": kind, "a": amount, "s": first_retry_seconds},
    )


# Claiming pushes next_attempt_at into the future, so the claim doubles as a lease: if this
# process dies while sending, the row becomes due again by itself. A refund waits for its
# payment's capture, because the bank refuses to refund money it has not seen captured.
_CLAIM = """
WITH next AS (
    SELECT r.id FROM payments.acquirer_reports r
     WHERE r.delivered_at IS NULL AND r.rejected_at IS NULL AND {which}
       AND NOT (r.kind = 'refund' AND EXISTS (
            SELECT 1 FROM payments.acquirer_reports c
             WHERE c.payment_id = r.payment_id AND c.kind = 'capture'
               AND c.delivered_at IS NULL AND c.rejected_at IS NULL))
     ORDER BY r.next_attempt_at, r.seq
     LIMIT 1 FOR UPDATE OF r SKIP LOCKED
)
UPDATE payments.acquirer_reports a
   SET attempts = a.attempts + 1,
       next_attempt_at = now() + make_interval(
           secs => LEAST(:cap, :first * power(2, LEAST(a.attempts, 10))))
  FROM next, payments.payments p
 WHERE a.id = next.id AND p.id = a.payment_id
RETURNING a.id, a.kind, a.payment_id, p.merchant_id, a.amount
"""
_CLAIM_ONE = text(_CLAIM.format(which="r.id = :id"))
_CLAIM_DUE = text(_CLAIM.format(which="r.next_attempt_at <= now()"))


async def claim(
    session: AsyncSession,
    first_retry_seconds: float,
    max_retry_seconds: float,
    report_id: str | None = None,
) -> Report | None:
    """Take one sendable report: the named one, or the one that has been due the longest."""
    params: dict[str, Any] = {"first": first_retry_seconds, "cap": max_retry_seconds}
    if report_id is not None:
        params["id"] = report_id
    row = (await session.execute(_CLAIM_DUE if report_id is None else _CLAIM_ONE, params)).first()
    return None if row is None else Report(*row)


async def mark_delivered(session: AsyncSession, report_id: str) -> None:
    await session.execute(
        text(
            "UPDATE payments.acquirer_reports SET delivered_at = now(), last_error = NULL"
            " WHERE id = :id AND delivered_at IS NULL AND rejected_at IS NULL"
        ),
        {"id": report_id},
    )


async def mark_rejected(session: AsyncSession, report_id: str, error: str) -> None:
    await session.execute(
        text(
            "UPDATE payments.acquirer_reports SET rejected_at = now(), last_error = :e"
            " WHERE id = :id AND delivered_at IS NULL AND rejected_at IS NULL"
        ),
        {"id": report_id, "e": error},
    )


async def note_failure(session: AsyncSession, report_id: str, error: str) -> None:
    await session.execute(
        text("UPDATE payments.acquirer_reports SET last_error = :e WHERE id = :id"),
        {"id": report_id, "e": error},
    )
