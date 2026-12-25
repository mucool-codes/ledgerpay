"""A bank that does not answer leaves the payment `created`; the resolver finishes it."""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from services.payments_api.container import Container
from services.payments_api.services.resolver import resolve_once
from tests.integration.payments_api.conftest import FakeAcquirer, Merchant, scalar

pytestmark = pytest.mark.integration


async def _age(engine: AsyncEngine, payment_id: str) -> None:
    async with engine.begin() as c:
        await c.execute(
            text("UPDATE payments.payments SET updated_at = now() - interval '1 hour' WHERE id=:p"),
            {"p": payment_id},
        )


async def test_timeout_keeps_payment_created_then_late_approval_is_applied_once(
    merchant: Merchant, acquirer: FakeAcquirer, container: Container, api_engine: AsyncEngine
) -> None:
    acquirer.mode = "timeout"  # the bank approves but its answer never reaches us
    r = await merchant.create_payment(20_000)
    assert r.status_code == 201 and r.json()["status"] == "created"
    pid = r.json()["id"]
    hist = (await merchant.get(pid))["history"]
    assert hist[-1]["reason"] == "acquirer_timeout"
    # Too fresh: the resolver leaves it alone.
    assert await resolve_once(container.factory, acquirer, min_age_seconds=3600) == 0
    # It cannot be captured while it is only `created`.
    assert (await merchant.capture(pid)).status_code == 409

    await _age(api_engine, pid)
    assert await resolve_once(container.factory, acquirer, min_age_seconds=60) == 1
    p = await merchant.get(pid)
    assert p["status"] == "authorized" and p["acquirer_ref"] == f"acq_{pid}"
    assert [h["actor"] for h in p["history"]][-1] == "resolver"
    # Running again changes nothing: a late approval is applied once.
    assert await resolve_once(container.factory, acquirer, min_age_seconds=0) == 0
    assert acquirer.authorize_calls == [pid]  # the bank was asked with the payment id, once
    assert (await merchant.capture(pid)).status_code == 200


async def test_resolver_resends_when_the_bank_never_saw_the_request(
    merchant: Merchant, acquirer: FakeAcquirer, container: Container, api_engine: AsyncEngine
) -> None:
    acquirer.mode = "pending"
    r = await merchant.create_payment(5_000)
    pid = r.json()["id"]
    assert r.json()["status"] == "created"
    acquirer.results.clear()
    acquirer.mode = "approve"
    await _age(api_engine, pid)
    assert await resolve_once(container.factory, acquirer, min_age_seconds=60) == 1
    assert (await merchant.get(pid))["status"] == "authorized"
    assert acquirer.authorize_calls == [pid, pid]  # same request id both times


async def test_resolver_applies_a_late_decline(
    merchant: Merchant, acquirer: FakeAcquirer, container: Container, api_engine: AsyncEngine
) -> None:
    acquirer.mode = "pending"
    pid = (await merchant.create_payment(5_000)).json()["id"]
    from services.payments_api.acquirer import AcquirerResult

    acquirer.results[pid] = AcquirerResult("declined", None, "insufficient_funds")
    await _age(api_engine, pid)
    await resolve_once(container.factory, acquirer, min_age_seconds=60)
    p = await merchant.get(pid)
    assert p["status"] == "failed" and p["history"][-1]["reason"] == "insufficient_funds"


async def test_several_workers_resolving_at_once_decide_each_payment_once(
    merchant: Merchant, acquirer: FakeAcquirer, container: Container, api_engine: AsyncEngine
) -> None:
    """Every API worker process runs its own resolver, so they do race for the same payments."""
    acquirer.mode = "timeout"
    pids = [(await merchant.create_payment(5_000)).json()["id"] for _ in range(10)]
    for pid in pids:
        await _age(api_engine, pid)
    decided = await asyncio.gather(
        *(resolve_once(container.factory, acquirer, min_age_seconds=60) for _ in range(4))
    )
    assert sum(decided) == len(pids)
    for pid in pids:
        moves = [h["to_status"] for h in (await merchant.get(pid))["history"]]
        assert moves.count("authorized") == 1
        events = await scalar(
            api_engine,
            "SELECT count(*) FROM payments.outbox"
            " WHERE aggregate_id = :p AND event_type = 'payment.authorized'",
            p=pid,
        )
        assert events == 1
