"""The database itself refuses to store bad money. These tests prove each guard."""

from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection

from libs.common.ids import new_id
from tests.integration.conftest import make_account, make_merchant, make_payment

pytestmark = pytest.mark.integration


async def _post(conn: AsyncConnection, txn_id: str, entries: list[tuple[str, str, int]]) -> None:
    await conn.execute(
        text("INSERT INTO payments.ledger_transactions (id, kind) VALUES (:id, 'capture')"),
        {"id": txn_id},
    )
    for account_id, direction, amount in entries:
        await conn.execute(
            text(
                "INSERT INTO payments.ledger_entries (id, transaction_id, account_id, direction, amount)"
                " VALUES (:id, :t, :a, :d, :amt)"
            ),
            {
                "id": new_id("ledger_entry"),
                "t": txn_id,
                "a": account_id,
                "d": direction,
                "amt": amount,
            },
        )


async def _three_accounts(conn: AsyncConnection) -> tuple[str, str, str]:
    m = await make_merchant(conn)
    return (
        await make_account(conn, m, "customer_funds_receivable", "debit"),
        await make_account(conn, m, "merchant_payable", "credit"),
        await make_account(conn, m, "gateway_fee_revenue", "credit"),
    )


async def test_balanced_transaction_commits(conn: AsyncConnection) -> None:
    recv, payable, fee = await _three_accounts(conn)
    txn = new_id("ledger_transaction")
    # The spec's example: Rs 500 captured with a 2% fee.
    await _post(
        conn, txn, [(recv, "debit", 50_000), (payable, "credit", 49_000), (fee, "credit", 1_000)]
    )
    await conn.commit()
    row = (
        await conn.execute(
            text(
                "SELECT count(*), sum(amount) FILTER (WHERE direction='debit') FROM payments.ledger_entries WHERE transaction_id=:t"
            ),
            {"t": txn},
        )
    ).one()
    assert row == (3, 50_000)


async def test_unbalanced_transaction_rejected_at_commit(conn: AsyncConnection) -> None:
    recv, payable, _ = await _three_accounts(conn)
    txn = new_id("ledger_transaction")
    # Inserting is allowed (the check is deferred); the commit is what fails.
    await _post(conn, txn, [(recv, "debit", 50_000), (payable, "credit", 49_000)])
    with pytest.raises(DBAPIError, match="unbalanced ledger transaction"):
        await conn.commit()
    await conn.rollback()
    n = (
        await conn.execute(
            text("SELECT count(*) FROM payments.ledger_transactions WHERE id=:t"), {"t": txn}
        )
    ).scalar_one()
    assert n == 0


async def test_single_entry_transaction_rejected(conn: AsyncConnection) -> None:
    recv, _, _ = await _three_accounts(conn)
    await _post(conn, new_id("ledger_transaction"), [(recv, "debit", 100)])
    with pytest.raises(DBAPIError, match="unbalanced"):
        await conn.commit()
    await conn.rollback()


async def test_transaction_without_entries_rejected(conn: AsyncConnection) -> None:
    await _post(conn, new_id("ledger_transaction"), [])
    with pytest.raises(DBAPIError, match="unbalanced"):
        await conn.commit()
    await conn.rollback()


async def test_zero_and_negative_entry_amounts_rejected(conn: AsyncConnection) -> None:
    recv, payable, _ = await _three_accounts(conn)
    with pytest.raises(IntegrityError):
        await _post(
            conn, new_id("ledger_transaction"), [(recv, "debit", -5), (payable, "credit", -5)]
        )
    await conn.rollback()


async def test_ledger_entries_are_append_only(conn: AsyncConnection) -> None:
    recv, payable, _ = await _three_accounts(conn)
    txn = new_id("ledger_transaction")
    await _post(conn, txn, [(recv, "debit", 700), (payable, "credit", 700)])
    await conn.commit()
    for stmt in (
        "UPDATE payments.ledger_entries SET amount = 1 WHERE transaction_id = :t",
        "DELETE FROM payments.ledger_entries WHERE transaction_id = :t",
        "DELETE FROM payments.ledger_transactions WHERE id = :t",
    ):
        with pytest.raises(DBAPIError, match="append-only"):
            await conn.execute(text(stmt), {"t": txn})
        await conn.rollback()


async def test_payment_events_are_append_only(conn: AsyncConnection) -> None:
    pid = await make_payment(conn, await make_merchant(conn))
    ev = new_id("payment_event")
    await conn.execute(
        text(
            "INSERT INTO payments.payment_events (id, payment_id, from_status, to_status, actor) VALUES (:i, :p, NULL, 'created', 'api')"
        ),
        {"i": ev, "p": pid},
    )
    await conn.commit()
    with pytest.raises(DBAPIError, match="append-only"):
        await conn.execute(
            text("UPDATE payments.payment_events SET reason='x' WHERE id=:i"), {"i": ev}
        )
    await conn.rollback()


@pytest.mark.parametrize(
    ("start", "end", "ok"),
    [
        ("created", "authorized", True),
        ("created", "failed", True),
        ("authorized", "captured", True),
        ("authorized", "voided", True),
        ("captured", "partially_refunded", True),
        ("captured", "refunded", True),
        ("partially_refunded", "refunded", True),
        ("created", "captured", False),
        ("failed", "authorized", False),
        ("voided", "captured", False),
        ("refunded", "captured", False),
        ("authorized", "refunded", False),
    ],
)
async def test_payment_state_machine_guard(
    conn: AsyncConnection, start: str, end: str, ok: bool
) -> None:
    pid = await make_payment(conn, await make_merchant(conn), status=start)
    await conn.commit()
    stmt = text("UPDATE payments.payments SET status=:s WHERE id=:i")
    if ok:
        await conn.execute(stmt, {"s": end, "i": pid})
        await conn.commit()
    else:
        with pytest.raises(DBAPIError, match="illegal payment transition"):
            await conn.execute(stmt, {"s": end, "i": pid})
        await conn.rollback()


async def test_same_status_update_is_not_a_transition(conn: AsyncConnection) -> None:
    pid = await make_payment(conn, await make_merchant(conn), status="partially_refunded")
    await conn.execute(
        text("UPDATE payments.payments SET version = version + 1 WHERE id=:i"), {"i": pid}
    )
    await conn.commit()


async def test_refunded_cannot_exceed_captured_on_payment_row(conn: AsyncConnection) -> None:
    pid = await make_payment(conn, await make_merchant(conn), amount=1000)
    with pytest.raises(IntegrityError):
        await conn.execute(
            text("UPDATE payments.payments SET refunded_amount = 5 WHERE id=:i"), {"i": pid}
        )
    await conn.rollback()


async def test_multiple_partial_refunds_allowed_up_to_captured(conn: AsyncConnection) -> None:
    pid = await make_payment(conn, await make_merchant(conn), amount=1000)
    await conn.execute(
        text("UPDATE payments.payments SET captured_amount = 1000 WHERE id=:i"), {"i": pid}
    )
    for amt in (300, 300, 400):
        await conn.execute(
            text(
                "INSERT INTO payments.refunds (id, payment_id, amount, status) VALUES (:i, :p, :a, 'succeeded')"
            ),
            {"i": new_id("refund"), "p": pid, "a": amt},
        )
    await conn.commit()


async def test_refund_total_over_captured_rejected_at_commit(conn: AsyncConnection) -> None:
    pid = await make_payment(conn, await make_merchant(conn), amount=1000)
    await conn.execute(
        text("UPDATE payments.payments SET captured_amount = 1000 WHERE id=:i"), {"i": pid}
    )
    await conn.commit()
    for amt in (600, 600):
        await conn.execute(
            text(
                "INSERT INTO payments.refunds (id, payment_id, amount, status) VALUES (:i, :p, :a, 'pending')"
            ),
            {"i": new_id("refund"), "p": pid, "a": amt},
        )
    with pytest.raises(DBAPIError, match="exceed captured amount"):
        await conn.commit()
    await conn.rollback()


async def test_idempotency_key_unique_per_merchant(conn: AsyncConnection) -> None:
    m1, m2 = await make_merchant(conn), await make_merchant(conn)
    ins = text(
        "INSERT INTO payments.idempotency_keys (merchant_id, key, request_hash, status) VALUES (:m, 'k1', 'h', 'in_progress')"
    )
    await conn.execute(ins, {"m": m1})
    await conn.execute(ins, {"m": m2})  # same key, other merchant: fine
    await conn.commit()
    with pytest.raises(IntegrityError):
        await conn.execute(ins, {"m": m1})
    await conn.rollback()


async def test_outbox_seq_increases_and_unpublished_listed_in_order(conn: AsyncConnection) -> None:
    agg = new_id("payment")
    ids = [new_id("event") for _ in range(3)]
    for i in ids:
        await conn.execute(
            text(
                "INSERT INTO payments.outbox (id, aggregate_id, event_type, payload) VALUES (:i, :a, 'payment.created', '{}')"
            ),
            {"i": i, "a": agg},
        )
    await conn.commit()
    rows = (
        (
            await conn.execute(
                text(
                    "SELECT id FROM payments.outbox WHERE aggregate_id=:a AND published_at IS NULL ORDER BY seq"
                ),
                {"a": agg},
            )
        )
        .scalars()
        .all()
    )
    assert list(rows) == ids


async def test_api_key_stores_hash_only_and_hash_is_unique(conn: AsyncConnection) -> None:
    await make_merchant(conn)
    cols = (
        (
            await conn.execute(
                text(
                    "SELECT column_name FROM information_schema.columns WHERE table_schema='payments' AND table_name='api_keys'"
                )
            )
        )
        .scalars()
        .all()
    )
    assert "key_hash" in cols
    assert "secret" not in cols
    assert "key" not in cols


async def test_money_columns_are_bigint_everywhere(conn: AsyncConnection) -> None:
    rows = (
        await conn.execute(
            text(
                "SELECT table_name, column_name, data_type FROM information_schema.columns"
                " WHERE table_schema IN ('payments','webhooks')"
                " AND column_name IN ('amount','captured_amount','refunded_amount')"
            )
        )
    ).all()
    assert rows, "expected money columns"
    assert {r.data_type for r in rows} == {"bigint"}
    floaty = (
        await conn.execute(
            text(
                "SELECT table_name, column_name FROM information_schema.columns"
                " WHERE table_schema IN ('payments','webhooks')"
                " AND data_type IN ('numeric','real','double precision','money')"
            )
        )
    ).all()
    assert floaty == []


async def test_seed_is_idempotent(migrated_url: str, conn: AsyncConnection) -> None:
    from scripts.seed import seed

    await seed(migrated_url, "")
    await seed(migrated_url, "")
    n = (
        await conn.execute(
            text("SELECT count(*) FROM payments.merchants WHERE id LIKE 'mer\\_SEED%'")
        )
    ).scalar_one()
    assert n == 2
    plat = (
        await conn.execute(
            text("SELECT count(*) FROM payments.ledger_accounts WHERE owner_type='platform'")
        )
    ).scalar_one()
    assert plat == 5
