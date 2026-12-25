"""Writing ledger transactions and reading balances. All SQL for the ledger lives here.

Only called inside a transaction the caller owns, so a ledger transaction commits or rolls
back together with the payment change that caused it.
"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from libs.common.ids import new_id
from libs.ledger.posting import Leg, assert_balanced

PLATFORM_ACCOUNTS: dict[str, str] = {
    "customer_funds_receivable": "debit",
    "gateway_fee_revenue": "credit",
    "refunds_payable": "credit",
    "acquirer_settlement": "debit",
    "rounding": "credit",
}

CREDIT_NORMAL = {"merchant_payable", "gateway_fee_revenue", "refunds_payable", "rounding"}


def platform_account_id(account_type: str) -> str:
    return f"acc_PLATFORM_{account_type.upper()}"


async def ensure_platform_accounts(session: AsyncSession) -> None:
    """Create the platform accounts if missing. Idempotent; same ids as scripts/seed.py."""
    for account_type, side in PLATFORM_ACCOUNTS.items():
        await session.execute(
            text(
                "INSERT INTO payments.ledger_accounts (id, owner_type, type, normal_side)"
                " VALUES (:id, 'platform', :t, :s) ON CONFLICT DO NOTHING"
            ),
            {"id": platform_account_id(account_type), "t": account_type, "s": side},
        )


async def create_merchant_account(session: AsyncSession, merchant_id: str) -> str:
    account_id = new_id("ledger_account")
    await session.execute(
        text(
            "INSERT INTO payments.ledger_accounts (id, owner_type, owner_id, type, normal_side)"
            " VALUES (:id, 'merchant', :m, 'merchant_payable', 'credit')"
        ),
        {"id": account_id, "m": merchant_id},
    )
    return account_id


async def merchant_payable_id(session: AsyncSession, merchant_id: str) -> str:
    row = (
        await session.execute(
            text(
                "SELECT id FROM payments.ledger_accounts"
                " WHERE owner_type = 'merchant' AND owner_id = :m AND type = 'merchant_payable'"
            ),
            {"m": merchant_id},
        )
    ).first()
    if row is None:
        raise LookupError(f"merchant {merchant_id} has no merchant_payable account")
    return str(row[0])


async def post_transaction(
    session: AsyncSession, *, payment_id: str, merchant_id: str, kind: str, legs: list[Leg]
) -> str:
    """Insert one ledger transaction with its entries. Checks the balance before insert; the
    deferred database trigger checks it again at commit."""
    assert_balanced(legs)
    merchant_account = await merchant_payable_id(session, merchant_id)
    resolved = [
        (
            merchant_account
            if leg.account == "merchant_payable"
            else platform_account_id(leg.account),
            leg,
        )
        for leg in legs
    ]
    # Fixed order (by account id) so concurrent writers touch rows in the same order.
    resolved.sort(key=lambda pair: (pair[0], pair[1].direction))
    txn_id = new_id("ledger_transaction")
    await session.execute(
        text(
            "INSERT INTO payments.ledger_transactions (id, payment_id, kind) VALUES (:id, :p, :k)"
        ),
        {"id": txn_id, "p": payment_id, "k": kind},
    )
    for account_id, leg in resolved:
        await session.execute(
            text(
                "INSERT INTO payments.ledger_entries"
                " (id, transaction_id, account_id, direction, amount)"
                " VALUES (:id, :t, :a, :d, :amt)"
            ),
            {
                "id": new_id("ledger_entry"),
                "t": txn_id,
                "a": account_id,
                "d": leg.direction,
                "amt": leg.amount,
            },
        )
    return txn_id


async def account_balance(session: AsyncSession, account_id: str) -> int:
    """Balance computed from entries, positive on the account's normal side."""
    row = (
        await session.execute(
            text(
                "SELECT a.normal_side,"
                " COALESCE(SUM(e.amount) FILTER (WHERE e.direction = 'debit'), 0),"
                " COALESCE(SUM(e.amount) FILTER (WHERE e.direction = 'credit'), 0)"
                " FROM payments.ledger_accounts a"
                " LEFT JOIN payments.ledger_entries e ON e.account_id = a.id"
                " WHERE a.id = :id GROUP BY a.normal_side"
            ),
            {"id": account_id},
        )
    ).first()
    if row is None:
        raise LookupError(account_id)
    side, debits, credits = row
    return int(credits - debits) if side == "credit" else int(debits - credits)
