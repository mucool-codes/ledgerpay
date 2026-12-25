"""A request that is slow, not dead, after a retry has taken its idempotency key over.

Found by the 10,000-client retry storm (journal 09b, ADR 015). Under heavy load a request can wait
longer than its 30-second lock. Its retry then owns the key while the first request still runs.
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from services.payments_api.container import Container
from services.payments_api.services.idempotency import ApiResult, Claim, Idempotency
from tests.integration.payments_api.conftest import (
    ADMIN_KEY,
    FakeAcquirer,
    Merchant,
    rows,
    scalar,
)
from tests.integration.payments_api.test_admin_and_webhooks import _delivery

pytestmark = pytest.mark.integration
KEY = "slow"
TABLES = (
    "merchants", "api_keys", "payments", "payment_events", "refunds", "ledger_accounts",
    "ledger_transactions", "ledger_entries", "outbox", "acquirer_reports", "idempotency_keys",
)  # fmt: skip


async def _expire(engine: AsyncEngine) -> None:
    async with engine.begin() as c:
        await c.execute(
            text(
                "UPDATE payments.idempotency_keys SET locked_until = now() - interval '1 second'"
                " WHERE key = :k AND status = 'in_progress'"
            ),
            {"k": KEY},
        )


async def _row_counts(engine: AsyncEngine) -> dict[str, int]:
    return {t: await scalar(engine, f"SELECT count(*) FROM payments.{t}") for t in TABLES}  # noqa: S608


@pytest.fixture(autouse=True)
async def _forget_the_key(api_engine: AsyncEngine) -> None:
    async with api_engine.begin() as c:  # admin keys share one scope, so clear it between tests
        await c.execute(text("DELETE FROM payments.idempotency_keys WHERE key = :k"), {"k": KEY})


class StallFirst:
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


async def _prepare(write: str, m: Merchant, engine: AsyncEngine) -> tuple[str, dict[str, Any]]:
    """Path and body of one write, with whatever has to exist before it."""
    if write == "create a merchant":
        return "/v1/merchants", {"name": "Slow Co"}
    if write == "issue an API key":
        return f"/v1/merchants/{m.id}/api_keys", {"mode": "test"}
    if write == "create a payment":
        return "/v1/payments", {"amount": 9_000}
    if write == "capture":
        return f"/v1/payments/{await m.authorized_payment()}/capture", {}
    if write == "void":
        return f"/v1/payments/{await m.authorized_payment()}/void", {}
    pid = await m.captured_payment()
    if write == "refund a part":
        return f"/v1/payments/{pid}/refunds", {"amount": 1_000}
    assert write == "re-send a webhook"
    event = (await rows(engine, "SELECT id FROM payments.outbox WHERE aggregate_id = :p", p=pid))[0]
    delivery = await _delivery(engine, m.id, event[0], 7, "dead_lettered")
    return f"/v1/webhook_deliveries/{delivery}/retry", {}


@pytest.mark.parametrize(
    "write",
    ["create a merchant", "issue an API key", "create a payment", "capture", "void",
     "refund a part", "re-send a webhook"],
)  # fmt: skip
async def test_the_first_request_finishing_after_its_retry_changes_nothing(
    write: str,
    merchant: Merchant,
    container: Container,
    api_engine: AsyncEngine,
    acquirer: FakeAcquirer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path, body = await _prepare(write, merchant, api_engine)
    key = ADMIN_KEY if path.startswith("/v1/merchants") else merchant.api_key
    headers = {"Authorization": f"Bearer {key}", "Idempotency-Key": KEY}

    async def send() -> httpx.Response:
        return await merchant.client.post(path, json=body, headers=headers)

    stall = StallFirst(container.payments._idem, monkeypatch)
    slow = asyncio.create_task(send())
    await stall.claimed.wait()
    await _expire(api_engine)
    retry = await send()
    assert retry.is_success and "Idempotent-Replayed" not in retry.headers

    before = await _row_counts(api_engine)
    asked, reported = list(acquirer.authorize_calls), list(acquirer.reports)
    stall.go_on.set()
    assert (await slow).status_code == 409
    assert await _row_counts(api_engine) == before
    assert acquirer.authorize_calls == asked  # the bank heard nothing from the late request
    assert acquirer.reports == reported

    again = await send()
    assert again.json() == retry.json() and again.headers["Idempotent-Replayed"] == "true"


async def test_the_first_request_finishing_while_its_retry_is_at_the_bank(
    merchant: Merchant,
    container: Container,
    api_engine: AsyncEngine,
    acquirer: FakeAcquirer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stall = StallFirst(container.payments._idem, monkeypatch)
    slow = asyncio.create_task(merchant.create_payment(9_000, idem=KEY))
    await stall.claimed.wait()
    await _expire(api_engine)
    acquirer.gate = asyncio.Event()
    retry = asyncio.create_task(merchant.create_payment(9_000, idem=KEY))
    await acquirer.entered.wait()
    stall.go_on.set()
    assert (await asyncio.wait_for(slow, 10)).status_code == 409  # it never gets to the bank
    acquirer.gate.set()
    done = await retry
    assert done.status_code == 201
    assert acquirer.authorize_calls == [done.json()["id"]]


async def test_losing_the_key_during_the_bank_call_leaves_one_payment_and_one_authorization(
    merchant: Merchant, api_engine: AsyncEngine, acquirer: FakeAcquirer
) -> None:
    """The bank has already been asked, so the retry must carry on with the same payment."""
    acquirer.gate = asyncio.Event()
    slow = asyncio.create_task(merchant.create_payment(9_000, idem=KEY))
    await acquirer.entered.wait()
    await _expire(api_engine)
    acquirer.entered.clear()
    retry = asyncio.create_task(merchant.create_payment(9_000, idem=KEY))
    await acquirer.entered.wait()
    acquirer.gate.set()
    answers = await asyncio.gather(slow, retry)
    assert sorted(r.status_code for r in answers) == [201, 409]
    pid = next(r.json()["id"] for r in answers if r.status_code == 201)
    # Both asked with the payment's own id, which the bank answers once.
    assert set(acquirer.authorize_calls) == set(acquirer.results) == {pid}
    mine = await rows(
        api_engine, "SELECT id, status FROM payments.payments WHERE merchant_id=:m", m=merchant.id
    )
    assert [tuple(r) for r in mine] == [(pid, "authorized")]
    authorized = (
        "SELECT count(*) FROM payments.outbox"
        " WHERE aggregate_id = :p AND event_type = 'payment.authorized'"
    )
    assert await scalar(api_engine, authorized, p=pid) == 1


async def test_a_late_failure_cannot_free_the_new_owners_key(
    merchant: Merchant,
    container: Container,
    api_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    idem = container.payments._idem
    stall = StallFirst(idem, monkeypatch)

    async def fails(_: Any) -> ApiResult:
        raise RuntimeError("no connection")

    slow = asyncio.create_task(idem.run(merchant.id, KEY, "hash", fails))
    await stall.claimed.wait()
    await _expire(api_engine)
    assert (await idem.claim(merchant.id, KEY, "hash")).replay is None  # a retry owns it now
    stall.go_on.set()
    with pytest.raises(RuntimeError):
        await slow
    left = "SELECT count(*) FROM payments.idempotency_keys WHERE merchant_id = :m AND key = :k"
    assert await scalar(api_engine, left, m=merchant.id, k=KEY) == 1


async def test_a_key_that_points_to_a_saved_payment_is_never_freed(
    merchant: Merchant,
    container: Container,
    api_engine: AsyncEngine,
    acquirer: FakeAcquirer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The commit worked but its confirmation was lost, so the request thinks that it failed. If it
    freed the key now, the retry would make a second payment."""
    real = container.payments._factory
    broken = False

    class LosesTheConfirmation:
        def __init__(self) -> None:
            self.session = real()

        async def __aenter__(self) -> Any:
            return await self.session.__aenter__()

        async def __aexit__(self, *exc: Any) -> None:
            nonlocal broken
            await self.session.__aexit__(*exc)
            if not broken:
                broken = True
                raise ConnectionError("connection lost during commit")

    monkeypatch.setattr(container.payments, "_factory", LosesTheConfirmation)
    with pytest.raises(ConnectionError):
        await merchant.create_payment(9_000, idem=KEY)
    await _expire(api_engine)
    assert (await merchant.create_payment(9_000, idem=KEY)).status_code == 201
    count = "SELECT count(*) FROM payments.payments WHERE merchant_id = :m"
    assert await scalar(api_engine, count, m=merchant.id) == 1
