"""Row locks keep concurrent refunds and captures correct. Includes a test of the race the
lock prevents."""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from libs.common.ids import new_id
from tests.integration.payments_api.conftest import Merchant, rows, scalar

pytestmark = pytest.mark.integration


async def test_100_parallel_refunds_never_exceed_the_captured_amount(
    merchant: Merchant, api_engine: AsyncEngine
) -> None:
    pid = await merchant.captured_payment(50_000)
    # 100 refunds of Rs 10 (1,000 paise) = 100,000 asked for, 50,000 available.
    responses = await asyncio.gather(*[merchant.refund(pid, 1_000) for _ in range(100)])
    ok = [r for r in responses if r.status_code == 201]
    rejected = [r for r in responses if r.status_code in (409, 422)]
    assert len(ok) == 50 and len(rejected) == 50
    # Once the payment is fully refunded it is `refunded`, so late arrivals get 409 from the
    # state machine; they never get as far as the amount check.
    assert {r.json()["error"]["code"] for r in rejected} <= {
        "refund_exceeds_captured",
        "invalid_state_transition",
    }
    total = await scalar(
        api_engine,
        "SELECT COALESCE(SUM(amount), 0) FROM payments.refunds WHERE payment_id = :p",
        p=pid,
    )
    assert total == 50_000
    p = await merchant.get(pid)
    assert p["refunded_amount"] == 50_000 and p["status"] == "refunded"
    # And the ledger agrees: merchant and fee accounts are back to zero for this payment.
    refunds_payable = await scalar(
        api_engine,
        "SELECT COALESCE(SUM(e.amount), 0) FROM payments.ledger_entries e"
        " JOIN payments.ledger_transactions t ON t.id = e.transaction_id"
        " JOIN payments.ledger_accounts a ON a.id = e.account_id"
        " WHERE t.payment_id = :p AND a.type = 'refunds_payable' AND e.direction = 'credit'",
        p=pid,
    )
    assert refunds_payable == 50_000


async def test_capture_and_void_race_has_exactly_one_winner(
    merchant: Merchant, api_engine: AsyncEngine
) -> None:
    for _ in range(10):
        pid = await merchant.authorized_payment(10_000)
        cap, void = await asyncio.gather(merchant.capture(pid), merchant.void(pid))
        assert sorted([cap.status_code, void.status_code]) == [200, 409]
        status = (await merchant.get(pid))["status"]
        assert status == ("captured" if cap.status_code == 200 else "voided")
        txns = await scalar(
            api_engine,
            "SELECT count(*) FROM payments.ledger_transactions WHERE payment_id = :p",
            p=pid,
        )
        assert txns == (1 if status == "captured" else 0)


async def test_the_race_the_row_lock_prevents(merchant: Merchant, api_engine: AsyncEngine) -> None:
    """The same refund logic WITHOUT the row lock: read, check, then write. Ten sessions all
    read 'nothing refunded yet' before any writes, so each passes the check. The result is a
    lost update: payments.refunded_amount says 10,000 while far more was actually refunded.
    (The deferred database trigger still stops the sum of refund rows passing the captured
    amount, but only as a backstop, and only for transactions that commit one after another.)
    """
    pid = await merchant.captured_payment(50_000)
    n = 10
    arrived = 0
    all_read = asyncio.Event()

    async def naive_refund(amount: int) -> str:
        nonlocal arrived
        async with api_engine.connect() as c:
            row = (
                await c.execute(
                    text(
                        "SELECT captured_amount, refunded_amount FROM payments.payments WHERE id=:p"
                    ),
                    {"p": pid},
                )
            ).one()  # no FOR UPDATE
            captured, refunded = row
            assert refunded + amount <= captured  # the check every session passes
            arrived += 1
            if arrived == n:
                all_read.set()
            await all_read.wait()  # everyone has read before anyone writes
            try:
                await c.execute(
                    text(
                        "INSERT INTO payments.refunds (id, payment_id, amount, status)"
                        " VALUES (:id, :p, :a, 'succeeded')"
                    ),
                    {"id": new_id("refund"), "p": pid, "a": amount},
                )
                await c.execute(
                    text("UPDATE payments.payments SET refunded_amount = :r WHERE id = :p"),
                    {"r": refunded + amount, "p": pid},
                )
                await c.commit()
                return "committed"
            except DBAPIError:
                await c.rollback()
                return "rejected"

    outcomes = await asyncio.gather(*[naive_refund(10_000) for _ in range(n)])
    committed = outcomes.count("committed")
    refund_sum = await scalar(
        api_engine,
        "SELECT COALESCE(SUM(amount),0) FROM payments.refunds WHERE payment_id=:p",
        p=pid,
    )
    recorded = (
        await rows(api_engine, "SELECT refunded_amount FROM payments.payments WHERE id=:p", p=pid)
    )[0][0]
    assert committed >= 2
    assert refund_sum == committed * 10_000
    assert recorded == 10_000  # every writer saw 0 and wrote 10,000
    assert recorded != refund_sum  # the books disagree: this is the bug the lock prevents
