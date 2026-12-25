"""Turn a payment change into an outbox row, in the caller's transaction."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from libs.events.schemas import EventType, PaymentData, RefundData
from services.payments_api.models import Payment, Refund
from services.payments_api.repositories import payments as repo


def payment_data(payment: Payment, reason: str | None = None) -> PaymentData:
    return PaymentData(
        payment_id=payment.id,
        merchant_id=payment.merchant_id,
        amount=payment.amount,
        currency="INR",
        status=payment.status,
        captured_amount=payment.captured_amount,
        refunded_amount=payment.refunded_amount,
        reason=reason,
    )


def emit_payment_event(
    session: AsyncSession, payment: Payment, event_type: EventType, reason: str | None = None
) -> str:
    """The outbox payload is the envelope's ``data`` object; the relay builds the envelope from
    id (event_id), event_type and created_at (occurred_at)."""
    data = payment_data(payment, reason).model_dump(mode="json")
    return repo.add_outbox(session, payment.id, event_type.value, data)


def emit_refund_event(
    session: AsyncSession, payment: Payment, refund: Refund, event_type: EventType
) -> str:
    data = RefundData(
        refund_id=refund.id,
        payment_id=payment.id,
        merchant_id=payment.merchant_id,
        amount=refund.amount,
        currency="INR",
        status=refund.status,
        payment_status=payment.status,
    ).model_dump(mode="json")
    return repo.add_outbox(session, payment.id, event_type.value, data)
