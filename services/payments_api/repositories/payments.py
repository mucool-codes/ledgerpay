"""SQL for payments, refunds, history and the outbox. No HTTP in here."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from libs.common.ids import new_id
from libs.common.telemetry.tracing import current_traceparent
from services.payments_api.models import OutboxRow, Payment, PaymentEvent, Refund


async def get_payment(
    session: AsyncSession, payment_id: str, merchant_id: str | None = None, *, lock: bool = False
) -> Payment | None:
    """Fetch a payment. ``lock=True`` is SELECT ... FOR UPDATE: it blocks until any other
    transaction holding this row commits, which is what serialises refunds and captures."""
    stmt = select(Payment).where(Payment.id == payment_id)
    if merchant_id is not None:
        stmt = stmt.where(Payment.merchant_id == merchant_id)
    if lock:
        stmt = stmt.with_for_update()
    return (await session.execute(stmt)).scalar_one_or_none()


def add_event(
    session: AsyncSession,
    payment_id: str,
    from_status: str | None,
    to_status: str,
    reason: str | None,
    actor: str,
) -> None:
    session.add(
        PaymentEvent(
            id=new_id("payment_event"),
            payment_id=payment_id,
            from_status=from_status,
            to_status=to_status,
            reason=reason,
            actor=actor,
        )
    )


def add_outbox(
    session: AsyncSession,
    aggregate_id: str,
    event_type: str,
    payload: dict[str, Any],
) -> str:
    event_id = new_id("event")
    session.add(
        OutboxRow(
            id=event_id,
            aggregate_id=aggregate_id,
            event_type=event_type,
            payload=payload,
            traceparent=current_traceparent(),
        )
    )
    return event_id


def add_refund(session: AsyncSession, payment_id: str, amount: int) -> Refund:
    refund = Refund(id=new_id("refund"), payment_id=payment_id, amount=amount, status="succeeded")
    session.add(refund)
    return refund


async def history(session: AsyncSession, payment_id: str) -> list[PaymentEvent]:
    stmt = (
        select(PaymentEvent)
        .where(PaymentEvent.payment_id == payment_id)
        .order_by(PaymentEvent.created_at, PaymentEvent.id)
    )
    return list((await session.execute(stmt)).scalars())


async def list_payments(
    session: AsyncSession,
    merchant_id: str,
    *,
    status: str | None,
    created_after: datetime | None,
    created_before: datetime | None,
    cursor: str | None,
    limit: int,
) -> list[Payment]:
    """Newest first. Payment ids are ULIDs, so ordering by id is ordering by creation time and
    the last id on a page is a stable cursor (no OFFSET, no skipped or repeated rows)."""
    stmt = select(Payment).where(Payment.merchant_id == merchant_id)
    if status:
        stmt = stmt.where(Payment.status == status)
    if created_after:
        stmt = stmt.where(Payment.created_at >= created_after)
    if created_before:
        stmt = stmt.where(Payment.created_at < created_before)
    if cursor:
        stmt = stmt.where(Payment.id < cursor)
    stmt = stmt.order_by(Payment.id.desc()).limit(limit + 1)
    return list((await session.execute(stmt)).scalars())


async def stale_created_ids(
    session: AsyncSession, older_than_seconds: float, limit: int
) -> list[str]:
    rows = await session.execute(
        text(
            "SELECT id FROM payments.payments WHERE status = 'created'"
            " AND updated_at <= now() - make_interval(secs => :s) ORDER BY id LIMIT :n"
        ),
        {"s": older_than_seconds, "n": limit},
    )
    return [r[0] for r in rows]


async def pending_amount(session: AsyncSession, merchant_id: str) -> int:
    row = await session.execute(
        text(
            "SELECT COALESCE(SUM(amount), 0) FROM payments.payments"
            " WHERE merchant_id = :m AND status = 'authorized'"
        ),
        {"m": merchant_id},
    )
    return int(row.scalar_one())
