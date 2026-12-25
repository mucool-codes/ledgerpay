"""Create, authorize, capture, void and refund through the API; invalid moves return 409."""

from __future__ import annotations

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from tests.integration.payments_api.conftest import (
    ADMIN_KEY,
    FakeAcquirer,
    Merchant,
    new_merchant,
    rows,
    scalar,
)

pytestmark = pytest.mark.integration


async def test_create_authorizes_with_the_bank(merchant: Merchant) -> None:
    r = await merchant.create_payment(50_000)
    assert r.status_code == 201
    body = r.json()
    assert body["status"] == "authorized"
    assert body["amount"] == 50_000
    assert body["acquirer_ref"].startswith("acq_pay_")
    assert r.headers["X-Request-Id"].startswith("req_")


async def test_declined_payment_fails(merchant: Merchant, acquirer: FakeAcquirer) -> None:
    acquirer.mode = "decline"
    r = await merchant.create_payment()
    assert r.status_code == 201
    assert r.json()["status"] == "failed"
    hist = (await merchant.get(r.json()["id"]))["history"]
    assert [(h["from_status"], h["to_status"]) for h in hist] == [
        (None, "created"),
        ("created", "failed"),
    ]
    assert hist[-1]["reason"] == "card_declined"


async def test_capture_posts_the_spec_example_to_the_ledger(
    merchant: Merchant, api_engine: AsyncEngine
) -> None:
    pid = await merchant.authorized_payment(50_000)
    r = await merchant.capture(pid)
    assert r.status_code == 200
    assert r.json()["status"] == "captured" and r.json()["captured_amount"] == 50_000
    entries = await rows(
        api_engine,
        "SELECT a.type, e.direction, e.amount FROM payments.ledger_entries e"
        " JOIN payments.ledger_transactions t ON t.id = e.transaction_id"
        " JOIN payments.ledger_accounts a ON a.id = e.account_id"
        " WHERE t.payment_id = :p ORDER BY e.amount DESC",
        p=pid,
    )
    assert [tuple(e) for e in entries] == [
        ("customer_funds_receivable", "debit", 50_000),
        ("merchant_payable", "credit", 49_000),
        ("gateway_fee_revenue", "credit", 1_000),
    ]
    bal = (
        await merchant.client.get(
            "/v1/balance", headers={"Authorization": f"Bearer {merchant.api_key}"}
        )
    ).json()
    assert bal["available"] == 49_000 and bal["pending"] == 0


async def test_pending_balance_counts_authorized_payments(merchant: Merchant) -> None:
    await merchant.authorized_payment(12_000)
    bal = (
        await merchant.client.get(
            "/v1/balance", headers={"Authorization": f"Bearer {merchant.api_key}"}
        )
    ).json()
    assert bal == {"object": "balance", "currency": "INR", "available": 0, "pending": 12_000}


async def test_partial_capture_posts_only_the_captured_amount(
    merchant: Merchant, api_engine: AsyncEngine
) -> None:
    pid = await merchant.authorized_payment(50_000)
    r = await merchant.capture(pid, amount=20_000)
    assert r.status_code == 200 and r.json()["captured_amount"] == 20_000
    assert (
        await scalar(
            api_engine,
            "SELECT sum(e.amount) FROM payments.ledger_entries e JOIN"
            " payments.ledger_transactions t ON t.id = e.transaction_id"
            " WHERE t.payment_id = :p AND e.direction = 'debit'",
            p=pid,
        )
        == 20_000
    )
    assert (await merchant.capture(pid, amount=20_000)).status_code == 409  # already captured


async def test_capture_more_than_authorized_is_rejected(merchant: Merchant) -> None:
    pid = await merchant.authorized_payment(10_000)
    r = await merchant.capture(pid, amount=10_001)
    assert r.status_code == 422 and r.json()["error"]["code"] == "amount_exceeds_authorized"
    assert (await merchant.get(pid))["status"] == "authorized"


async def test_void_authorized_payment(merchant: Merchant) -> None:
    pid = await merchant.authorized_payment()
    r = await merchant.void(pid)
    assert r.status_code == 200 and r.json()["status"] == "voided"


async def test_refunds_partial_then_full(merchant: Merchant, api_engine: AsyncEngine) -> None:
    pid = await merchant.captured_payment(50_000)
    r1 = await merchant.refund(pid, 20_000)
    assert r1.status_code == 201
    assert r1.json()["payment_status"] == "partially_refunded"
    # A second partial refund is allowed up to the captured amount.
    r2 = await merchant.refund(pid, 10_000)
    assert r2.status_code == 201 and r2.json()["payment_status"] == "partially_refunded"
    r3 = await merchant.refund(pid)  # the rest
    assert r3.status_code == 201
    assert r3.json()["amount"] == 20_000 and r3.json()["payment_status"] == "refunded"
    p = await merchant.get(pid)
    assert p["refunded_amount"] == 50_000 and p["status"] == "refunded"
    # Fully refunded: the merchant and the fee account both net to zero.
    net = await scalar(
        api_engine,
        "SELECT COALESCE(SUM(CASE WHEN e.direction='credit' THEN e.amount ELSE -e.amount END),0)"
        " FROM payments.ledger_entries e JOIN payments.ledger_transactions t ON t.id = e.transaction_id"
        " JOIN payments.ledger_accounts a ON a.id = e.account_id"
        " WHERE t.payment_id = :p AND a.type IN ('merchant_payable','gateway_fee_revenue')",
        p=pid,
    )
    assert net == 0


async def test_refund_more_than_captured_is_rejected(merchant: Merchant) -> None:
    pid = await merchant.captured_payment(10_000)
    assert (await merchant.refund(pid, 6_000)).status_code == 201
    r = await merchant.refund(pid, 4_001)
    assert r.status_code == 422 and r.json()["error"]["code"] == "refund_exceeds_captured"


@pytest.mark.parametrize(
    "setup, op",
    [
        ("created_via_failed", "capture"),
        ("authorized", "refund"),
        ("authorized", "capture_twice"),
        ("captured", "void"),
        ("captured", "capture"),
        ("voided", "capture"),
        ("refunded", "refund"),
        ("refunded", "void"),
    ],
)
async def test_invalid_transitions_return_409(
    merchant: Merchant, acquirer: FakeAcquirer, setup: str, op: str
) -> None:
    if setup == "created_via_failed":
        acquirer.mode = "decline"
        pid = str((await merchant.create_payment()).json()["id"])
    elif setup == "authorized":
        pid = await merchant.authorized_payment()
    elif setup == "captured":
        pid = await merchant.captured_payment()
    elif setup == "voided":
        pid = await merchant.authorized_payment()
        assert (await merchant.void(pid)).status_code == 200
    else:
        pid = await merchant.captured_payment()
        assert (await merchant.refund(pid)).status_code == 201
    before = await merchant.get(pid)
    if op == "capture_twice":
        assert (await merchant.capture(pid)).status_code == 200
        r = await merchant.capture(pid)
    elif op == "capture":
        r = await merchant.capture(pid)
    elif op == "void":
        r = await merchant.void(pid)
    else:
        r = await merchant.refund(pid)
    assert r.status_code == 409, r.text
    assert r.json()["error"]["code"] == "invalid_state_transition"
    after = await merchant.get(pid)
    if op != "capture_twice":
        assert after == before  # no trace: same status, same history


async def test_get_and_list_with_filters_and_cursor(merchant: Merchant) -> None:
    ids = [await merchant.authorized_payment(1_000 + i) for i in range(5)]
    await merchant.capture(ids[0])
    h = {"Authorization": f"Bearer {merchant.api_key}"}
    page1 = (await merchant.client.get("/v1/payments?limit=2", headers=h)).json()
    assert [p["id"] for p in page1["data"]] == [ids[4], ids[3]] and page1["has_more"]
    page2 = (
        await merchant.client.get(f"/v1/payments?limit=2&cursor={page1['next_cursor']}", headers=h)
    ).json()
    assert [p["id"] for p in page2["data"]] == [ids[2], ids[1]]
    page3 = (
        await merchant.client.get(f"/v1/payments?limit=2&cursor={page2['next_cursor']}", headers=h)
    ).json()
    assert [p["id"] for p in page3["data"]] == [ids[0]] and not page3["has_more"]
    captured = (await merchant.client.get("/v1/payments?status=captured", headers=h)).json()
    assert [p["id"] for p in captured["data"]] == [ids[0]]
    future = (
        await merchant.client.get("/v1/payments?created_after=2999-01-01T00:00:00Z", headers=h)
    ).json()
    assert future["data"] == []
    bad = await merchant.client.get("/v1/payments?status=nope", headers=h)
    assert bad.status_code == 422


async def test_a_merchant_cannot_see_another_merchants_payment(
    merchant: Merchant, client: httpx.AsyncClient
) -> None:
    other = await new_merchant(client)
    pid = await merchant.authorized_payment()
    r = await client.get(
        f"/v1/payments/{pid}", headers={"Authorization": f"Bearer {other.api_key}"}
    )
    assert r.status_code == 404
    assert (await other.capture(pid)).status_code == 404


async def test_state_changes_write_audit_rows_and_outbox_events(
    merchant: Merchant, api_engine: AsyncEngine
) -> None:
    pid = await merchant.captured_payment(50_000)
    await merchant.refund(pid, 10_000)
    events = await rows(
        api_engine,
        "SELECT event_type, payload FROM payments.outbox WHERE aggregate_id = :p ORDER BY seq",
        p=pid,
    )
    assert [e[0] for e in events] == [
        "payment.created",
        "payment.authorized",
        "payment.captured",
        "refund.created",
        "refund.succeeded",
    ]
    captured = events[2][1]
    assert captured["status"] == "captured" and captured["captured_amount"] == 50_000
    assert events[3][1]["payment_status"] == "partially_refunded"
    hist = (await merchant.get(pid))["history"]
    assert [h["to_status"] for h in hist] == [
        "created",
        "authorized",
        "captured",
        "partially_refunded",
    ]


async def test_auth_and_validation_errors_use_one_shape(
    merchant: Merchant, client: httpx.AsyncClient
) -> None:
    def shape(r: httpx.Response, status: int, code: str) -> None:
        assert r.status_code == status, r.text
        err = r.json()["error"]
        assert set(err) == {"type", "code", "message", "request_id"}
        assert err["code"] == code and err["request_id"] == r.headers["X-Request-Id"]

    idem = {"Idempotency-Key": "x"}
    shape(await client.post("/v1/payments", json={"amount": 1}), 401, "missing_api_key")
    bad = {"Authorization": "Bearer lp_test_nope", **idem}
    shape(
        await client.post("/v1/payments", json={"amount": 1}, headers=bad), 401, "invalid_api_key"
    )
    good = {"Authorization": f"Bearer {merchant.api_key}"}
    shape(
        await client.post("/v1/payments", json={"amount": 1}, headers=good),
        400,
        "idempotency_key_required",
    )
    for body in ({"amount": 0}, {"amount": -5}, {"amount": 10.5}, {"amount": "100"}, {}):
        r = await client.post("/v1/payments", json=body, headers={**good, **idem})
        shape(r, 422, "validation_error")
    r = await client.post("/v1/payments", json={"amount": 100_000_001}, headers={**good, **idem})
    shape(r, 422, "amount_too_large")
    shape(await client.get("/v1/nope"), 404, "route_not_found")
    # An API key is not an admin key and the reverse.
    shape(
        await client.post("/v1/merchants", json={"name": "x"}, headers={**good, **idem}),
        401,
        "invalid_admin_key",
    )
    admin = {"Authorization": f"Bearer {ADMIN_KEY}", **idem}
    shape(
        await client.post("/v1/payments", json={"amount": 1}, headers=admin), 401, "invalid_api_key"
    )


async def test_api_key_is_stored_hashed_and_shown_once(
    merchant: Merchant, api_engine: AsyncEngine
) -> None:
    stored = await rows(
        api_engine,
        "SELECT key_hash, key_prefix FROM payments.api_keys WHERE merchant_id = :m",
        m=merchant.id,
    )
    assert len(stored) == 1
    assert stored[0][0] != merchant.api_key and len(stored[0][0]) == 64
    assert merchant.api_key.startswith(stored[0][1])
    secret = await scalar(
        api_engine,
        "SELECT webhook_secret_encrypted FROM payments.merchants WHERE id = :m",
        m=merchant.id,
    )
    assert merchant.webhook_secret not in secret  # encrypted at rest


async def test_health_endpoints(client: httpx.AsyncClient) -> None:
    assert (await client.get("/healthz")).json() == {"status": "ok"}
    r = await client.get("/readyz")  # postgres is up; redis and kafka are not in this test
    assert r.json()["checks"]["postgres"] is True
