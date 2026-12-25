import json
import time
from collections.abc import AsyncIterator

import httpx
import pytest

from tests.merchant_server.app import create_app
from tests.merchant_server.signing import sign

SECRET = "whsec_t"


def _event(n: int, payment: str = "pay_1", at: str = "2026-01-01T00:00:00Z") -> bytes:
    return json.dumps(
        {
            "event_id": f"evt_{n}",
            "event_type": "payment.created",
            "version": 1,
            "occurred_at": at,
            "data": {"payment_id": payment},
        }
    ).encode()


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(secret=SECRET)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://m") as c:
        yield c


async def _send(c: httpx.AsyncClient, body: bytes, header: str | None = None) -> httpx.Response:
    headers = {"Ledgerpay-Signature": header if header is not None else sign(SECRET, body)}
    return await c.post("/webhook", content=body, headers=headers)


async def test_valid_event_is_applied(client: httpx.AsyncClient) -> None:
    assert (await _send(client, _event(1))).status_code == 200
    effects = (await client.get("/control/effects")).json()
    assert [e["event_id"] for e in effects] == ["evt_1"]


async def test_bad_signature_is_rejected_and_not_applied(client: httpx.AsyncClient) -> None:
    r = await _send(client, _event(1), header=sign("wrong", _event(1)))
    assert r.status_code == 400
    s = (await client.get("/control/summary")).json()
    assert s["rejected_bad_signature"] == 1
    assert s["effects"] == 0


async def test_old_timestamp_is_rejected(client: httpx.AsyncClient) -> None:
    body = _event(1)
    old = sign(SECRET, body, timestamp=int(time.time()) - 301)
    assert (await _send(client, body, header=old)).status_code == 400


async def test_duplicate_event_is_acknowledged_but_applied_once(client: httpx.AsyncClient) -> None:
    for _ in range(3):
        assert (await _send(client, _event(1))).status_code == 200
    s = (await client.get("/control/summary")).json()
    assert s["requests"] == 3
    assert s["effects"] == 1
    assert s["duplicates_acknowledged"] == 2


async def test_error_mode_and_fail_next(client: httpx.AsyncClient) -> None:
    await client.put("/control/behavior", json={"mode": "error", "status_code": 503})
    assert (await _send(client, _event(1))).status_code == 503
    assert (await client.get("/control/effects")).json() == []  # a failed answer applies nothing
    await client.put("/control/behavior", json={"fail_next": 2})
    codes = [(await _send(client, _event(1))).status_code for _ in range(3)]
    assert codes == [500, 500, 200]
    assert len((await client.get("/control/effects")).json()) == 1


async def test_ordering_violation_is_reported(client: httpx.AsyncClient) -> None:
    await _send(client, _event(1, at="2026-01-01T00:00:05Z"))
    await _send(client, _event(2, at="2026-01-01T00:00:01Z"))  # older, arrives later
    await _send(client, _event(3, payment="pay_2", at="2026-01-01T00:00:00Z"))  # other payment
    s = (await client.get("/control/summary")).json()
    assert [v["event_id"] for v in s["order_violations"]] == ["evt_2"]


async def test_reset_clears_everything(client: httpx.AsyncClient) -> None:
    await client.put("/control/behavior", json={"mode": "error"})
    await _send(client, _event(1))
    await client.post("/control/reset")
    s = (await client.get("/control/summary")).json()
    assert s["requests"] == 0
    assert (await _send(client, _event(1))).status_code == 200


async def test_malformed_body_is_400(client: httpx.AsyncClient) -> None:
    assert (await _send(client, b"not json")).status_code == 400
