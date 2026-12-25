"""Random sequences of 1,000 operations through the real API: the books always balance."""

from __future__ import annotations

import random

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from tests.integration.payments_api.conftest import FakeAcquirer, Merchant, rows, scalar

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("seed", [1, 2, 3])
async def test_1000_random_operations_leave_every_transaction_balanced(
    seed: int, merchant: Merchant, api_engine: AsyncEngine, acquirer: FakeAcquirer
) -> None:
    rng = random.Random(seed)  # noqa: S311 - reproducible test data, not security
    payments: list[str] = []
    accepted = rejected = 0
    for _ in range(1_000):
        op = rng.choice(["create", "create", "capture", "capture", "void", "refund", "refund"])
        if op == "create" or not payments:
            acquirer.mode = rng.choice(["approve", "approve", "approve", "decline"])
            r = await merchant.create_payment(rng.randint(1, 2_000_000))
            payments.append(r.json()["id"])
        else:
            pid = rng.choice(payments)
            if op == "capture":
                amount = rng.choice([None, rng.randint(1, 2_000_000)])
                r = await merchant.capture(pid, amount)
            elif op == "void":
                r = await merchant.void(pid)
            else:
                amount = rng.choice([None, rng.randint(1, 500_000), rng.randint(1, 2_000_000)])
                r = await merchant.refund(pid, amount)
        assert r.status_code in (200, 201, 409, 422), r.text  # never a 5xx
        accepted += r.status_code < 300
        rejected += r.status_code >= 300
    assert accepted > 300 and rejected > 50  # the sequence exercised both paths

    # 1. Every ledger transaction of this merchant balances and has at least two entries.
    bad = await rows(
        api_engine,
        "SELECT t.id FROM payments.ledger_transactions t JOIN payments.payments p ON p.id = t.payment_id"
        " JOIN payments.ledger_entries e ON e.transaction_id = t.id WHERE p.merchant_id = :m"
        " GROUP BY t.id HAVING count(*) < 2"
        " OR sum(e.amount) FILTER (WHERE e.direction='debit')"
        " <> sum(e.amount) FILTER (WHERE e.direction='credit')",
        m=merchant.id,
    )
    assert bad == []
    # 2. Per payment: refunds never exceed captures, and the stored totals match the rows.
    mismatches = await rows(
        api_engine,
        "SELECT p.id FROM payments.payments p WHERE p.merchant_id = :m AND ("
        " p.refunded_amount > p.captured_amount"
        " OR p.refunded_amount <> COALESCE((SELECT SUM(amount) FROM payments.refunds r WHERE r.payment_id = p.id), 0)"
        " OR (p.status IN ('created','authorized','failed','voided')"
        "     AND (p.captured_amount <> 0 OR p.refunded_amount <> 0))"
        " OR (p.status = 'refunded' AND p.refunded_amount <> p.captured_amount)"
        " OR (p.status = 'partially_refunded' AND p.refunded_amount >= p.captured_amount))",
        m=merchant.id,
    )
    assert mismatches == []
    # 3. The ledger agrees with the payments table: what the merchant and the gateway keep
    #    for a payment is exactly captured minus refunded.
    off = await rows(
        api_engine,
        "SELECT p.id FROM payments.payments p WHERE p.merchant_id = :m AND p.captured_amount > 0"
        " AND p.captured_amount - p.refunded_amount <> COALESCE((SELECT SUM(CASE WHEN e.direction='credit'"
        " THEN e.amount ELSE -e.amount END) FROM payments.ledger_entries e"
        " JOIN payments.ledger_transactions t ON t.id = e.transaction_id"
        " JOIN payments.ledger_accounts a ON a.id = e.account_id"
        " WHERE t.payment_id = p.id AND a.type IN ('merchant_payable','gateway_fee_revenue')), 0)",
        m=merchant.id,
    )
    assert off == []
    # 4. Audit history is complete: each payment's last history row matches its status.
    stale = await scalar(
        api_engine,
        "SELECT count(*) FROM payments.payments p WHERE p.merchant_id = :m AND p.status <> ("
        " SELECT to_status FROM payments.payment_events e WHERE e.payment_id = p.id"
        " ORDER BY e.created_at DESC, e.id DESC LIMIT 1)",
        m=merchant.id,
    )
    assert stale == 0
