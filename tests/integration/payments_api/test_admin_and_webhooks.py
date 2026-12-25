from __future__ import annotations

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from libs.common.ids import new_id
from tests.integration.payments_api.conftest import ADMIN_KEY, Merchant, new_merchant, rows

pytestmark = pytest.mark.integration


async def test_admin_replay_returns_the_same_secret_but_stores_it_sealed(
    client: httpx.AsyncClient, api_engine: AsyncEngine
) -> None:
    admin = {"Authorization": f"Bearer {ADMIN_KEY}", "Idempotency-Key": "admin-replay"}
    first = await client.post("/v1/merchants", json={"name": "Replay Co"}, headers=admin)
    again = await client.post("/v1/merchants", json={"name": "Replay Co"}, headers=admin)
    assert first.status_code == 201 and again.json() == first.json()
    assert again.headers["Idempotent-Replayed"] == "true"
    stored = await rows(
        api_engine,
        "SELECT response_body::text FROM payments.idempotency_keys WHERE key = 'admin-replay'",
    )
    assert first.json()["webhook_secret"] not in stored[0][0]  # secrets never sit in plaintext
    count = await rows(
        api_engine, "SELECT count(*) FROM payments.merchants WHERE name = 'Replay Co'"
    )
    assert count[0][0] == 1


async def test_creating_a_merchant_creates_its_ledger_account(
    client: httpx.AsyncClient, api_engine: AsyncEngine
) -> None:
    m = await new_merchant(client, webhook_url="https://merchant.example/hook")
    accounts = await rows(
        api_engine,
        "SELECT type, normal_side FROM payments.ledger_accounts WHERE owner_id = :m",
        m=m.id,
    )
    assert [tuple(a) for a in accounts] == [("merchant_payable", "credit")]
    bad = await client.post(
        "/v1/merchants",
        json={"name": "x", "webhook_url": "ftp://nope"},
        headers={"Authorization": f"Bearer {ADMIN_KEY}", "Idempotency-Key": "bad-url"},
    )
    assert bad.status_code == 422 and bad.json()["error"]["code"] == "invalid_webhook_url"


async def _delivery(
    engine: AsyncEngine, merchant_id: str, event_id: str, attempt: int, status: str
) -> str:
    did = new_id("webhook_delivery")
    async with engine.begin() as c:
        await c.execute(
            text(
                "INSERT INTO webhooks.webhook_deliveries"
                " (id, event_id, merchant_id, attempt, status, response_code, latency_ms)"
                " VALUES (:i, :e, :m, :a, :s, 500, 12)"
            ),
            {"i": did, "e": event_id, "m": merchant_id, "a": attempt, "s": status},
        )
    return did


async def test_delivery_log_and_resend_of_a_dead_lettered_event(
    merchant: Merchant, api_engine: AsyncEngine
) -> None:
    pid = await merchant.authorized_payment()
    event_id = (
        await rows(
            api_engine,
            "SELECT id FROM payments.outbox WHERE aggregate_id=:p AND event_type='payment.authorized'",
            p=pid,
        )
    )[0][0]
    first = await _delivery(api_engine, merchant.id, event_id, 1, "failed")
    last = await _delivery(api_engine, merchant.id, event_id, 2, "dead_lettered")
    h = {"Authorization": f"Bearer {merchant.api_key}"}
    log = (await merchant.client.get("/v1/webhook_deliveries", headers=h)).json()
    assert [(d["attempt"], d["is_latest"]) for d in log["data"]] == [(2, True), (1, False)]
    only = (
        await merchant.client.get("/v1/webhook_deliveries?status=dead_lettered", headers=h)
    ).json()
    assert [d["id"] for d in only["data"]] == [last]

    # Re-sending an attempt that is not the latest state is fine: the event is what matters.
    r = await merchant.client.post(
        f"/v1/webhook_deliveries/{first}/retry", headers=merchant.headers("resend-1")
    )
    assert r.status_code == 202 and r.json()["event_id"] == event_id
    again = await merchant.client.post(
        f"/v1/webhook_deliveries/{first}/retry", headers=merchant.headers("resend-1")
    )
    assert again.json() == r.json()  # idempotent: one outbox row
    resend = await rows(
        api_engine,
        "SELECT aggregate_id, payload FROM payments.outbox WHERE event_type='webhook.resend'"
        " AND aggregate_id = :p",
        p=pid,
    )
    assert len(resend) == 1 and resend[0][1]["event_id"] == event_id


async def test_cannot_resend_a_delivered_event_or_someone_elses(
    merchant: Merchant, api_engine: AsyncEngine, client: httpx.AsyncClient
) -> None:
    pid = await merchant.authorized_payment()
    event_id = (
        await rows(
            api_engine, "SELECT id FROM payments.outbox WHERE aggregate_id=:p LIMIT 1", p=pid
        )
    )[0][0]
    ok = await _delivery(api_engine, merchant.id, event_id, 1, "succeeded")
    r = await merchant.client.post(f"/v1/webhook_deliveries/{ok}/retry", headers=merchant.headers())
    assert r.status_code == 409 and r.json()["error"]["code"] == "not_dead_lettered"
    other = await new_merchant(client)
    r = await client.post(f"/v1/webhook_deliveries/{ok}/retry", headers=other.headers())
    assert r.status_code == 404
