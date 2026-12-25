"""Business rules for payments and refunds. Routes call in here; SQL lives in repositories."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from libs.common.ids import new_id
from libs.common.logging import bind_context, get_logger
from libs.events.schemas import EventType
from libs.ledger import store as ledger
from libs.ledger.posting import capture_legs, refund_legs
from services.payments_api import state_machine as sm
from services.payments_api.acquirer import (
    Acquirer,
    AcquirerRejected,
    AcquirerResult,
    AcquirerUnavailable,
)
from services.payments_api.auth import MerchantContext
from services.payments_api.errors import ApiError, conflict, invalid_request, not_found
from services.payments_api.models import Payment, Refund
from services.payments_api.repositories import payments as repo
from services.payments_api.services import events
from services.payments_api.services.idempotency import ApiResult, Idempotency

log = get_logger("payments_api.payments")

SessionFactory = async_sessionmaker[AsyncSession]


# ------------------------------------------------------------------ output shapes
def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


def payment_out(payment: Payment) -> dict[str, Any]:
    return {
        "id": payment.id,
        "object": "payment",
        "merchant_id": payment.merchant_id,
        "amount": payment.amount,
        "currency": payment.currency,
        "status": payment.status,
        "captured_amount": payment.captured_amount,
        "refunded_amount": payment.refunded_amount,
        "acquirer_ref": payment.acquirer_ref,
        "created_at": _iso(payment.created_at),
        "updated_at": _iso(payment.updated_at),
    }


def refund_out(refund: Refund, payment: Payment) -> dict[str, Any]:
    return {
        "id": refund.id,
        "object": "refund",
        "payment_id": refund.payment_id,
        "amount": refund.amount,
        "currency": "INR",
        "status": refund.status,
        "payment_status": payment.status,
        "payment_refunded_amount": payment.refunded_amount,
        "created_at": _iso(refund.created_at),
    }


# ------------------------------------------------------------------ transitions
def _transition(
    session: AsyncSession,
    payment: Payment,
    to_status: str,
    reason: str | None,
    actor: str,
) -> None:
    """Move a payment through the state machine and write its audit row."""
    try:
        sm.ensure_transition(payment.status, to_status, payment.id)
    except sm.InvalidTransition as exc:
        raise conflict("invalid_state_transition", str(exc)) from exc
    repo.add_event(session, payment.id, payment.status, to_status, reason, actor)
    payment.status = to_status
    payment.updated_at = datetime.now(UTC)


async def apply_acquirer_result(
    session: AsyncSession,
    payment: Payment,
    result: AcquirerResult | None,
    actor: str,
    *,
    record_timeout: bool = True,
) -> None:
    """Apply the bank's answer to a payment still in `created`. ``None`` means no answer."""
    if payment.status != "created":
        return  # someone (the resolver, a retry) already decided it
    if result is None or result.status == "pending":
        if record_timeout:  # an audit row, not a transition: the payment stays `created`
            repo.add_event(session, payment.id, "created", "created", "acquirer_timeout", actor)
            payment.updated_at = datetime.now(UTC)
        return
    if result.status == "approved":
        payment.acquirer_ref = result.acquirer_ref
        _transition(session, payment, "authorized", None, actor)
        events.emit_payment_event(session, payment, EventType.PAYMENT_AUTHORIZED)
    else:
        reason = result.reason or "declined"
        _transition(session, payment, "failed", reason, actor)
        events.emit_payment_event(session, payment, EventType.PAYMENT_FAILED, reason)


class PaymentService:
    def __init__(
        self,
        factory: SessionFactory,
        idem: Idempotency,
        acquirer: Acquirer,
        max_amount: int,
    ) -> None:
        self._factory = factory
        self._idem = idem
        self._acquirer = acquirer
        self._max_amount = max_amount

    # ------------------------------------------------------------ create
    async def create(
        self, merchant: MerchantContext, key: str, req_hash: str, amount: int
    ) -> ApiResult:
        if amount > self._max_amount:
            raise invalid_request(
                "amount_too_large", f"amount may be at most {self._max_amount} paise"
            )
        claim = await self._idem.claim(merchant.id, key, req_hash)
        if claim.replay is not None:
            return claim.replay

        marker_saved = False
        try:
            payment_id = (claim.resume or {}).get("payment_id")
            if payment_id is None:
                # Phase 1: the payment exists, as `created`, before the bank hears of it. The
                # idempotency marker commits with it, so a retry after a crash finds this
                # payment instead of making a second one.
                async with self._factory() as s, s.begin():
                    payment = Payment(
                        id=new_id("payment"),
                        merchant_id=merchant.id,
                        amount=amount,
                        currency="INR",
                        status="created",
                    )
                    s.add(payment)
                    await s.flush()
                    repo.add_event(s, payment.id, None, "created", None, "api")
                    events.emit_payment_event(s, payment, EventType.PAYMENT_CREATED)
                    await self._idem.save_marker(s, merchant.id, key, {"payment_id": payment.id})
                    payment_id = payment.id
                marker_saved = True
            else:
                marker_saved = True
            bind_context(payment_id=payment_id)

            # Phase 2: ask the bank, outside any DB transaction. The request id is the payment
            # id, so asking again can never create a second authorization.
            result: AcquirerResult | None
            try:
                result = await self._acquirer.authorize(
                    payment_id, amount, "INR", payment_id, merchant.id
                )
            except AcquirerUnavailable as exc:
                log.warning("acquirer_unavailable", error=str(exc))
                result = None

            # Phase 3: record the answer and complete the idempotency key, atomically.
            async with self._factory() as s, s.begin():
                locked = await repo.get_payment(s, payment_id, lock=True)
                assert locked is not None
                await apply_acquirer_result(s, locked, result, "api")
                out = ApiResult(201, payment_out(locked))
                await self._idem.complete(s, merchant.id, key, out)
            return out
        except Exception:
            if not marker_saved:
                await self._idem.release(merchant.id, key)
            raise  # else: leave the key locked; it expires and a retry resumes this payment

    # ------------------------------------------------------------ capture / void
    async def capture(
        self,
        merchant: MerchantContext,
        key: str,
        req_hash: str,
        payment_id: str,
        amount: int | None,
    ) -> ApiResult:
        async def work(s: AsyncSession) -> ApiResult:
            payment = await self._locked(s, merchant, payment_id)
            take = payment.amount if amount is None else amount
            if take > payment.amount:
                raise invalid_request(
                    "amount_exceeds_authorized", "capture amount is more than the authorized amount"
                )
            _transition(s, payment, "captured", None, "api")
            payment.captured_amount = take
            await ledger.post_transaction(
                s,
                payment_id=payment.id,
                merchant_id=merchant.id,
                kind="capture",
                legs=capture_legs(take),
            )
            events.emit_payment_event(s, payment, EventType.PAYMENT_CAPTURED)
            await s.flush()
            return ApiResult(200, payment_out(payment))

        result = await self._idem.run(merchant.id, key, req_hash, work)
        if not result.replayed:
            await self._report(
                "capture",
                f"cap_{payment_id}",
                {
                    "authorization_request_id": payment_id,
                    "amount": result.body["captured_amount"],
                    "payment_id": payment_id,
                    "merchant_id": merchant.id,
                },
            )
        return result

    async def void(
        self, merchant: MerchantContext, key: str, req_hash: str, payment_id: str
    ) -> ApiResult:
        async def work(s: AsyncSession) -> ApiResult:
            payment = await self._locked(s, merchant, payment_id)
            _transition(s, payment, "voided", None, "api")
            events.emit_payment_event(s, payment, EventType.PAYMENT_VOIDED)
            await s.flush()
            return ApiResult(200, payment_out(payment))

        result = await self._idem.run(merchant.id, key, req_hash, work)
        if not result.replayed:
            await self._report(
                "void", f"void_{payment_id}", {"authorization_request_id": payment_id}
            )
        return result

    # ------------------------------------------------------------ refunds
    async def refund(
        self,
        merchant: MerchantContext,
        key: str,
        req_hash: str,
        payment_id: str,
        amount: int | None,
    ) -> ApiResult:
        async def work(s: AsyncSession) -> ApiResult:
            payment = await self._locked(s, merchant, payment_id)
            refundable = payment.captured_amount - payment.refunded_amount
            if payment.status not in ("captured", "partially_refunded"):
                raise conflict(
                    "invalid_state_transition",
                    f"cannot refund a payment that is {payment.status}",
                )
            take = refundable if amount is None else amount
            if take <= 0 or take > refundable:
                raise invalid_request(
                    "refund_exceeds_captured",
                    f"only {refundable} paise can still be refunded on this payment",
                )
            before = payment.refunded_amount
            payment.refunded_amount = before + take
            target = sm.refund_target(payment.captured_amount, payment.refunded_amount)
            if payment.status == target:  # a second partial refund: not a transition
                repo.add_event(s, payment.id, target, target, "refund", "api")
                payment.updated_at = datetime.now(UTC)
            else:
                _transition(s, payment, target, "refund", "api")
            refund = repo.add_refund(s, payment.id, take)
            await s.flush()  # the refund row must exist before it is referenced below
            await ledger.post_transaction(
                s,
                payment_id=payment.id,
                merchant_id=merchant.id,
                kind="refund",
                legs=refund_legs(payment.captured_amount, before, take),
            )
            events.emit_refund_event(s, payment, refund, EventType.REFUND_CREATED)
            events.emit_refund_event(s, payment, refund, EventType.REFUND_SUCCEEDED)
            await s.flush()
            await s.refresh(refund)
            return ApiResult(201, refund_out(refund, payment))

        result = await self._idem.run(merchant.id, key, req_hash, work)
        if not result.replayed:
            await self._report(
                "refund",
                f"rep_{result.body['id']}",
                {
                    "authorization_request_id": payment_id,
                    "amount": result.body["amount"],
                    "payment_id": payment_id,
                    "merchant_id": merchant.id,
                },
            )
        return result

    async def _report(
        self, kind: Literal["capture", "refund", "void"], request_id: str, body: dict[str, Any]
    ) -> None:
        """Tell the bank what moved, after our commit. Best effort: a lost report is not a
        failed capture. It shows up as a real mismatch for the reconciler. The request id is
        derived from our own ids, so a retry of the same action reuses it."""
        try:
            await self._acquirer.report(kind, request_id, body)
        except (AcquirerUnavailable, AcquirerRejected) as exc:
            log.error("acquirer_report_failed", kind=kind, request_id=request_id, error=str(exc))

    async def _locked(self, s: AsyncSession, merchant: MerchantContext, payment_id: str) -> Payment:
        """Load the merchant's payment with SELECT ... FOR UPDATE. Every capture, void and
        refund passes through here, which is what serialises them per payment."""
        payment = await repo.get_payment(s, payment_id, merchant.id, lock=True)
        if payment is None:
            raise not_found("payment")
        bind_context(payment_id=payment.id)
        return payment

    # ------------------------------------------------------------ reads
    async def get(self, merchant: MerchantContext, payment_id: str) -> dict[str, Any]:
        async with self._factory() as s:
            payment = await repo.get_payment(s, payment_id, merchant.id)
            if payment is None:
                raise not_found("payment")
            hist = await repo.history(s, payment_id)
            out = payment_out(payment)
            out["history"] = [
                {
                    "from_status": h.from_status,
                    "to_status": h.to_status,
                    "reason": h.reason,
                    "actor": h.actor,
                    "created_at": _iso(h.created_at),
                }
                for h in hist
            ]
            return out

    async def list(
        self,
        merchant: MerchantContext,
        *,
        status: str | None,
        created_after: datetime | None,
        created_before: datetime | None,
        cursor: str | None,
        limit: int,
    ) -> dict[str, Any]:
        if status is not None and status not in sm.STATUSES:
            raise invalid_request("invalid_status", f"unknown status {status!r}")
        async with self._factory() as s:
            rows = await repo.list_payments(
                s,
                merchant.id,
                status=status,
                created_after=created_after,
                created_before=created_before,
                cursor=cursor,
                limit=limit,
            )
        page = rows[:limit]
        return {
            "object": "list",
            "data": [payment_out(p) for p in page],
            "has_more": len(rows) > limit,
            "next_cursor": page[-1].id if len(rows) > limit else None,
        }

    async def balance(self, merchant: MerchantContext) -> dict[str, Any]:
        async with self._factory() as s:
            account = await ledger.merchant_payable_id(s, merchant.id)
            return {
                "object": "balance",
                "currency": "INR",
                "available": await ledger.account_balance(s, account),
                "pending": await repo.pending_amount(s, merchant.id),
            }


__all__ = ["ApiError", "PaymentService", "payment_out"]
