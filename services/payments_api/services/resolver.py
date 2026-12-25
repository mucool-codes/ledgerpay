"""Background job: resolve payments an acquirer timeout left in `created`.

When the bank stalls, the payment stays `created` with reason acquirer_timeout. This job
asks the bank for the result with the same acquirer request id (the payment id), so a late
approval is applied once and a request the bank never saw is sent again without risk of a
double authorization (the bank is idempotent on that id).
"""

from __future__ import annotations

import asyncio
import contextlib

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from libs.common.logging import get_logger
from services.payments_api.acquirer import Acquirer, AcquirerResult, AcquirerUnavailable
from services.payments_api.repositories import payments as repo
from services.payments_api.services.payments import apply_acquirer_result

log = get_logger("payments_api.resolver")


async def resolve_once(
    factory: async_sessionmaker[AsyncSession],
    acquirer: Acquirer,
    min_age_seconds: float,
    batch: int = 50,
) -> int:
    """One pass. Returns how many payments were decided (authorized or failed)."""
    async with factory() as s:
        ids = await repo.stale_created_ids(s, min_age_seconds, batch)
    decided = 0
    for payment_id in ids:
        try:
            result = await acquirer.lookup(payment_id)
            if result is None:  # the bank never saw it: send it, same request id
                async with factory() as s:
                    payment = await repo.get_payment(s, payment_id)
                    if payment is None or payment.status != "created":
                        continue
                    amount = payment.amount
                result = await acquirer.authorize(payment_id, amount, "INR")
        except AcquirerUnavailable as exc:
            log.warning("resolver_acquirer_unavailable", payment_id=payment_id, error=str(exc))
            continue
        if result.status == "pending":
            continue
        decided += await _apply(factory, payment_id, result)
    return decided


async def _apply(
    factory: async_sessionmaker[AsyncSession], payment_id: str, result: AcquirerResult
) -> int:
    async with factory() as s, s.begin():
        payment = await repo.get_payment(s, payment_id, lock=True)
        if payment is None or payment.status != "created":
            return 0
        await apply_acquirer_result(s, payment, result, "resolver", record_timeout=False)
        log.info("payment_resolved", payment_id=payment_id, status=payment.status)
        return 1


async def run_forever(
    factory: async_sessionmaker[AsyncSession],
    acquirer: Acquirer,
    interval: float,
    min_age: float,
) -> None:
    while True:
        try:
            await resolve_once(factory, acquirer, min_age)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.error("resolver_pass_failed", error=type(exc).__name__)
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.sleep(interval)
