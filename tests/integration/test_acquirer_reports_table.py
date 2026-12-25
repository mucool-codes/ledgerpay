"""The guards on payments.acquirer_reports (migration 0003)."""

from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection

from tests.integration.conftest import make_merchant, make_payment

pytestmark = pytest.mark.integration

INSERT = (
    "INSERT INTO payments.acquirer_reports (id, payment_id, kind, amount) VALUES (:id, :p, :k, :a)"
)


async def _payment(conn: AsyncConnection) -> str:
    return await make_payment(conn, await make_merchant(conn))


async def test_a_new_report_is_due_at_once_and_open(conn: AsyncConnection) -> None:
    pid = await _payment(conn)
    await conn.execute(text(INSERT), {"id": f"cap_{pid}", "p": pid, "k": "capture", "a": 500})
    row = (
        await conn.execute(
            text(
                "SELECT attempts, next_attempt_at <= now(), delivered_at, rejected_at"
                " FROM payments.acquirer_reports WHERE id = :id"
            ),
            {"id": f"cap_{pid}"},
        )
    ).one()
    assert tuple(row) == (0, True, None, None)


async def test_the_same_action_cannot_be_queued_twice(conn: AsyncConnection) -> None:
    pid = await _payment(conn)
    params = {"id": f"cap_{pid}", "p": pid, "k": "capture", "a": 500}
    await conn.execute(text(INSERT), params)
    with pytest.raises(IntegrityError):
        await conn.execute(text(INSERT), params)


@pytest.mark.parametrize(
    ("kind", "amount"), [("capture", None), ("refund", None), ("void", 5), ("capture", 0), ("x", 5)]
)
async def test_bad_reports_are_refused(
    conn: AsyncConnection, kind: str, amount: int | None
) -> None:
    pid = await _payment(conn)
    with pytest.raises(IntegrityError):
        await conn.execute(text(INSERT), {"id": f"r_{pid}", "p": pid, "k": kind, "a": amount})


async def test_a_report_cannot_be_both_delivered_and_rejected(conn: AsyncConnection) -> None:
    pid = await _payment(conn)
    await conn.execute(text(INSERT), {"id": f"void_{pid}", "p": pid, "k": "void", "a": None})
    with pytest.raises(IntegrityError):
        await conn.execute(
            text(
                "UPDATE payments.acquirer_reports SET delivered_at = now(), rejected_at = now()"
                " WHERE payment_id = :p"
            ),
            {"p": pid},
        )
