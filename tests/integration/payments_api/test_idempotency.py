"""The idempotency contract, including 1,000 concurrent identical requests."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from services.payments_api.container import Container
from services.payments_api.services.idempotency import ApiResult, Claim, Idempotency
from tests.integration.payments_api.conftest import FakeAcquirer, Merchant, scalar

pytestmark = pytest.mark.integration


async def test_replay_returns_stored_response_without_side_effects(
    merchant: Merchant, api_engine: AsyncEngine, acquirer: FakeAcquirer
) -> None:
    first = await merchant.create_payment(50_000, idem="same-key")
    again = await merchant.create_payment(50_000, idem="same-key")
    assert first.status_code == again.status_code == 201
    assert again.json() == first.json()
    assert "Idempotent-Replayed" not in first.headers
    assert again.headers["Idempotent-Replayed"] == "true"
    assert (
        await scalar(
            api_engine,
            "SELECT count(*) FROM payments.payments WHERE merchant_id = :m",
            m=merchant.id,
        )
        == 1
    )
    assert len(acquirer.authorize_calls) == 1  # the bank was asked once


async def test_capture_replay_posts_one_ledger_transaction(
    merchant: Merchant, api_engine: AsyncEngine
) -> None:
    pid = await merchant.authorized_payment()
    results = [await merchant.capture(pid, idem="cap-1") for _ in range(5)]
    assert [r.status_code for r in results] == [200] * 5
    assert (
        await scalar(
            api_engine,
            "SELECT count(*) FROM payments.ledger_transactions WHERE payment_id = :p",
            p=pid,
        )
        == 1
    )


async def test_same_key_different_body_is_422(merchant: Merchant) -> None:
    assert (await merchant.create_payment(50_000, idem="k")).status_code == 201
    r = await merchant.create_payment(50_001, idem="k")
    assert r.status_code == 422 and r.json()["error"]["code"] == "idempotency_key_reused"


async def test_same_key_on_a_different_path_is_422(merchant: Merchant) -> None:
    pid = await merchant.authorized_payment()
    assert (await merchant.capture(pid, idem="shared")).status_code == 200
    r = await merchant.refund(pid, 100, idem="shared")
    assert r.status_code == 422 and r.json()["error"]["code"] == "idempotency_key_reused"


async def test_in_progress_returns_409_then_the_result_once_done(
    merchant: Merchant, acquirer: FakeAcquirer
) -> None:
    acquirer.gate = asyncio.Event()
    slow = asyncio.create_task(merchant.create_payment(7_000, idem="slow"))
    await acquirer.entered.wait()  # the first request is now inside the bank call
    r = await merchant.create_payment(7_000, idem="slow")
    assert r.status_code == 409 and r.json()["error"]["code"] == "idempotency_in_progress"
    acquirer.gate.set()
    done = await slow
    assert done.status_code == 201
    replay = await merchant.create_payment(7_000, idem="slow")
    assert replay.json() == done.json() and replay.headers["Idempotent-Replayed"] == "true"


async def test_failed_request_releases_the_key(merchant: Merchant) -> None:
    pid = await merchant.authorized_payment(10_000)
    bad = await merchant.capture(pid, amount=99_999, idem="retry-me")  # 422, rolled back
    assert bad.status_code == 422
    # The work left no trace, so the key was released: the same key can carry a fixed request.
    ok = await merchant.capture(pid, amount=10_000, idem="retry-me")
    assert ok.status_code == 200 and ok.json()["status"] == "captured"


async def test_crashed_request_resumes_the_same_payment_after_the_lock_expires(
    merchant: Merchant, api_engine: AsyncEngine, acquirer: FakeAcquirer, container: object
) -> None:
    """Simulate a crash between 'payment saved' and 'bank answered': the payment exists as
    `created`, the key is in_progress. After locked_until passes, a retry must finish that
    payment, not create a second one."""
    acquirer.gate = asyncio.Event()  # the first request hangs inside the bank call...
    hung = asyncio.create_task(merchant.create_payment(9_000, idem="crash"))
    await acquirer.entered.wait()  # the first request is now inside the bank call
    hung.cancel()  # ...and "dies": cancelled, leaving the key locked and the payment `created`
    await asyncio.gather(hung, return_exceptions=True)
    assert (
        await scalar(
            api_engine,
            "SELECT status FROM payments.idempotency_keys WHERE merchant_id=:m AND key='crash'",
            m=merchant.id,
        )
        == "in_progress"
    )
    r = await merchant.create_payment(9_000, idem="crash")
    assert r.status_code == 409  # still locked
    async with api_engine.begin() as c:
        await c.execute(
            text(
                "UPDATE payments.idempotency_keys SET locked_until = now() - interval '1 second'"
                " WHERE merchant_id = :m AND key = 'crash'"
            ),
            {"m": merchant.id},
        )
    acquirer.gate.set()
    r = await merchant.create_payment(9_000, idem="crash")
    assert r.status_code == 201 and r.json()["status"] == "authorized"
    assert (
        await scalar(
            api_engine,
            "SELECT count(*) FROM payments.payments WHERE merchant_id = :m",
            m=merchant.id,
        )
        == 1
    )
    assert set(acquirer.authorize_calls) == {r.json()["id"]}  # same acquirer request id both times


async def test_1000_concurrent_identical_creates_make_one_payment(
    merchant: Merchant, api_engine: AsyncEngine, acquirer: FakeAcquirer
) -> None:
    n = 1_000
    responses = await asyncio.gather(
        *[merchant.create_payment(50_000, idem="storm") for _ in range(n)]
    )
    codes = [r.status_code for r in responses]
    created = [
        r for r in responses if r.status_code == 201 and "Idempotent-Replayed" not in r.headers
    ]
    replays = [r for r in responses if r.status_code == 201 and "Idempotent-Replayed" in r.headers]
    in_progress = [r for r in responses if r.status_code == 409]
    assert len(created) == 1
    assert len(created) + len(replays) + len(in_progress) == n, set(codes)
    assert {r.json()["id"] for r in created + replays} == {created[0].json()["id"]}
    assert (
        await scalar(
            api_engine,
            "SELECT count(*) FROM payments.payments WHERE merchant_id = :m",
            m=merchant.id,
        )
        == 1
    )
    assert len(acquirer.authorize_calls) == 1
    # Capture it with another storm: one payment, one ledger transaction.
    pid = created[0].json()["id"]
    caps = await asyncio.gather(*[merchant.capture(pid, idem="cap-storm") for _ in range(200)])
    assert (
        sum(1 for r in caps if r.status_code == 200 and "Idempotent-Replayed" not in r.headers) == 1
    )
    assert (
        await scalar(
            api_engine,
            "SELECT count(*) FROM payments.ledger_transactions WHERE payment_id = :p",
            p=pid,
        )
        == 1
    )


# ------------------------------------------------------------------ an owner that is slow, not dead
# Found by the 10,000-client retry storm (journal 09b). Under heavy load a request can wait longer
# than its 30-second lock. A retry then takes the key over while the first request is still alive.


async def _expire(engine: AsyncEngine, merchant: Merchant, key: str) -> None:
    async with engine.begin() as c:
        await c.execute(
            text(
                "UPDATE payments.idempotency_keys SET locked_until = now() - interval '1 second'"
                " WHERE merchant_id = :m AND key = :k"
            ),
            {"m": merchant.id, "k": key},
        )


class _StallFirst:
    """Holds the first claimer back right after its claim, like a wait for a free connection."""

    def __init__(self, idem: Idempotency, monkeypatch: pytest.MonkeyPatch) -> None:
        self.claimed, self.go_on = asyncio.Event(), asyncio.Event()
        self._real = idem.claim
        monkeypatch.setattr(idem, "claim", self._claim)

    async def _claim(self, *args: Any) -> Claim:
        claim = await self._real(*args)
        if not self.claimed.is_set():
            self.claimed.set()
            await self.go_on.wait()
        return claim


async def test_a_slow_request_that_lost_its_lock_cannot_make_a_second_payment(
    merchant: Merchant,
    container: Container,
    api_engine: AsyncEngine,
    acquirer: FakeAcquirer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stall = _StallFirst(container.payments._idem, monkeypatch)
    slow = asyncio.create_task(merchant.create_payment(9_000, idem="slow"))
    await stall.claimed.wait()
    await _expire(api_engine, merchant, "slow")
    retry = await merchant.create_payment(9_000, idem="slow")
    assert retry.status_code == 201
    stall.go_on.set()
    late = await slow
    assert late.status_code == 409 and late.json()["error"]["code"] == "idempotency_in_progress"
    count = "SELECT count(*) FROM payments.payments WHERE merchant_id = :m"
    assert await scalar(api_engine, count, m=merchant.id) == 1
    assert acquirer.authorize_calls == [retry.json()["id"]]
    again = await merchant.create_payment(9_000, idem="slow")
    assert again.json() == retry.json()


async def test_a_slow_refund_that_lost_its_lock_cannot_refund_twice(
    merchant: Merchant,
    container: Container,
    api_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pid = await merchant.authorized_payment(10_000)
    assert (await merchant.capture(pid)).status_code == 200
    stall = _StallFirst(container.payments._idem, monkeypatch)
    slow = asyncio.create_task(merchant.refund(pid, 1_000, idem="slow-refund"))
    await stall.claimed.wait()
    await _expire(api_engine, merchant, "slow-refund")
    assert (await merchant.refund(pid, 1_000, idem="slow-refund")).status_code == 201
    stall.go_on.set()
    assert (await slow).status_code == 409
    refunded = "SELECT refunded_amount FROM payments.payments WHERE id = :p"
    assert await scalar(api_engine, refunded, p=pid) == 1_000


async def test_a_request_that_lost_its_lock_cannot_free_the_new_owners_key(
    merchant: Merchant,
    container: Container,
    api_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    idem = container.payments._idem
    stall = _StallFirst(idem, monkeypatch)

    async def fails(_: Any) -> ApiResult:
        raise RuntimeError("no connection")

    slow = asyncio.create_task(idem.run(merchant.id, "freed", "hash", fails))
    await stall.claimed.wait()
    await _expire(api_engine, merchant, "freed")
    assert (await idem.claim(merchant.id, "freed", "hash")).token  # a retry owns it now
    stall.go_on.set()
    with pytest.raises(RuntimeError):
        await slow
    left = "SELECT count(*) FROM payments.idempotency_keys WHERE merchant_id = :m AND key = 'freed'"
    assert await scalar(api_engine, left, m=merchant.id) == 1
