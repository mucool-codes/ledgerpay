import asyncio
from collections.abc import AsyncIterator

import httpx
import pytest

from services.mock_acquirer.app import create_app
from services.mock_acquirer.config import AcquirerConfig

H = "X-Acquirer-Request-Id"
BODY = {"amount": 50_000, "currency": "INR"}


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(AcquirerConfig(seed=1, timeout_delay_s=0.3, slow_delay_s=0.1))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        yield c


async def test_approve_by_default(client: httpx.AsyncClient) -> None:
    r = await client.post("/v1/authorize", json=BODY, headers={H: "r1"})
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "approved"
    assert body["request_id"] == "r1"
    assert body["acquirer_ref"].startswith("acq_")
    assert body["reason"] is None


async def test_same_request_id_returns_same_result_and_one_call(client: httpx.AsyncClient) -> None:
    first = (await client.post("/v1/authorize", json=BODY, headers={H: "r1"})).json()
    again = (await client.post("/v1/authorize", json=BODY, headers={H: "r1"})).json()
    assert first == again
    calls = (await client.get("/admin/calls")).json()
    assert calls == [{"request_id": "r1", "outcome": "approve"}]


async def test_request_id_reused_with_different_amount_is_422(client: httpx.AsyncClient) -> None:
    await client.post("/v1/authorize", json=BODY, headers={H: "r1"})
    r = await client.post("/v1/authorize", json={**BODY, "amount": 1}, headers={H: "r1"})
    assert r.status_code == 422


async def test_concurrent_same_id_creates_one_authorization(client: httpx.AsyncClient) -> None:
    rs = await asyncio.gather(
        *[client.post("/v1/authorize", json=BODY, headers={H: "same"}) for _ in range(50)]
    )
    assert {r.json()["acquirer_ref"] for r in rs} and len(
        {r.json()["acquirer_ref"] for r in rs}
    ) == 1
    assert len((await client.get("/admin/calls")).json()) == 1


async def test_decline_has_reason_and_no_ref(client: httpx.AsyncClient) -> None:
    r = await client.post("/v1/authorize", json={**BODY, "simulate": "decline"}, headers={H: "d1"})
    body = r.json()
    assert body["status"] == "declined"
    assert body["acquirer_ref"] is None
    assert body["reason"] in {"insufficient_funds", "do_not_honor", "card_declined"}


@pytest.mark.parametrize("bad", [0, -5, 1.5, "100", True])
async def test_amount_must_be_positive_integer(client: httpx.AsyncClient, bad: object) -> None:
    r = await client.post(
        "/v1/authorize", json={"amount": bad, "currency": "INR"}, headers={H: "x"}
    )
    assert r.status_code == 422


async def test_missing_header_and_bad_currency(client: httpx.AsyncClient) -> None:
    assert (await client.post("/v1/authorize", json=BODY)).status_code == 400
    r = await client.post("/v1/authorize", json={**BODY, "currency": "USD"}, headers={H: "x"})
    assert r.status_code == 422


async def test_error_outcome_is_503_and_stores_nothing(client: httpx.AsyncClient) -> None:
    r = await client.post("/v1/authorize", json={**BODY, "simulate": "error"}, headers={H: "e1"})
    assert r.status_code == 503
    assert (await client.get("/v1/authorizations/e1")).status_code == 404
    # A retry with the same id and no forced failure goes through.
    assert (await client.post("/v1/authorize", json=BODY, headers={H: "e1"})).status_code == 200


async def test_timeout_approved_hangs_then_lookup_shows_late_approval(
    client: httpx.AsyncClient,
) -> None:
    r = await client.post(
        "/v1/authorize", json={**BODY, "simulate": "timeout_approved"}, headers={H: "t1"}
    )
    assert r.status_code == 504  # after the 0.3 s delay; a real client gave up earlier
    # The retry with the same id must NOT create a second approval.
    again = await client.get("/v1/authorizations/t1")
    assert again.json()["status"] == "approved"
    ref = again.json()["acquirer_ref"]
    replay = await client.post("/v1/authorize", json=BODY, headers={H: "t1"})
    assert replay.json()["acquirer_ref"] == ref
    assert len((await client.get("/admin/calls")).json()) == 1


async def test_lookup_is_pending_before_the_late_result_is_ready(
    client: httpx.AsyncClient,
) -> None:
    task = asyncio.create_task(
        client.post(
            "/v1/authorize", json={**BODY, "simulate": "timeout_approved"}, headers={H: "t2"}
        )
    )
    await asyncio.sleep(0.05)
    body = (await client.get("/v1/authorizations/t2")).json()
    assert body["status"] == "pending"
    assert body["acquirer_ref"] is None
    await task
    assert (await client.get("/v1/authorizations/t2")).json()["status"] == "approved"


async def test_timeout_lost_leaves_no_record(client: httpx.AsyncClient) -> None:
    r = await client.post(
        "/v1/authorize", json={**BODY, "simulate": "timeout_lost"}, headers={H: "l1"}
    )
    assert r.status_code == 504
    assert (await client.get("/v1/authorizations/l1")).status_code == 404


async def test_slow_answers_normally_after_delay(client: httpx.AsyncClient) -> None:
    r = await client.post("/v1/authorize", json={**BODY, "simulate": "slow"}, headers={H: "s1"})
    assert r.status_code == 200
    assert r.json()["status"] == "approved"


async def test_unknown_simulate_value_is_422(client: httpx.AsyncClient) -> None:
    r = await client.post("/v1/authorize", json={**BODY, "simulate": "nope"}, headers={H: "z"})
    assert r.status_code == 422


async def test_probabilities_are_seeded_and_reproducible() -> None:
    async def run() -> list[str]:
        app = create_app(AcquirerConfig(seed=42, p_decline=0.5))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://t"
        ) as c:
            out = []
            for i in range(40):
                r = await c.post("/v1/authorize", json=BODY, headers={H: f"p{i}"})
                out.append(r.json()["status"])
            return out

    a, b = await run(), await run()
    assert a == b
    assert 0 < a.count("declined") < 40


async def test_config_rejects_probabilities_over_one(client: httpx.AsyncClient) -> None:
    r = await client.put("/admin/config", json={"p_decline": 0.7, "p_error": 0.7})
    assert r.status_code == 422


async def test_config_can_change_at_runtime(client: httpx.AsyncClient) -> None:
    await client.put("/admin/config", json={"p_decline": 1.0, "seed": 3})
    r = await client.post("/v1/authorize", json=BODY, headers={H: "c1"})
    assert r.json()["status"] == "declined"
    await client.post("/admin/reset")
    r = await client.post("/v1/authorize", json=BODY, headers={H: "c1"})
    assert r.json()["status"] == "approved"


# ---- settlement file -------------------------------------------------------------------


def _rows(csv_text: str) -> list[dict[str, str]]:
    import csv
    import io

    return list(csv.DictReader(io.StringIO(csv_text)))


async def _three(client: httpx.AsyncClient) -> None:
    for i in (1, 2, 3):
        await client.post(
            "/v1/authorize",
            json={**BODY, "amount": i * 1000, "payment_id": f"pay_{i}", "merchant_id": "mer_1"},
            headers={H: f"s{i}"},
        )
    await client.post("/v1/authorize", json={**BODY, "simulate": "decline"}, headers={H: "dx"})


async def test_settlement_lists_only_approved(client: httpx.AsyncClient) -> None:
    await _three(client)
    rows = _rows((await client.get("/v1/settlement")).text)
    assert [(r["payment_id"], r["amount"]) for r in rows] == [
        ("pay_1", "1000"),
        ("pay_2", "2000"),
        ("pay_3", "3000"),
    ]
    assert all(r["acquirer_ref"].startswith("acq_") for r in rows)


async def test_injected_missing_wrong_amount_and_duplicate(client: httpx.AsyncClient) -> None:
    await _three(client)
    await client.post("/admin/settlement/inject", json={"kind": "missing", "request_id": "s1"})
    await client.post(
        "/admin/settlement/inject", json={"kind": "wrong_amount", "request_id": "s2", "delta": -1}
    )
    await client.post("/admin/settlement/inject", json={"kind": "duplicate", "request_id": "s3"})
    rows = _rows((await client.get("/v1/settlement")).text)
    assert [(r["payment_id"], r["amount"]) for r in rows] == [
        ("pay_2", "1999"),
        ("pay_3", "3000"),
        ("pay_3", "3000"),
    ]
    # Clearing the injections restores the true file: the records were never changed.
    await client.delete("/admin/settlement/inject")
    assert len(_rows((await client.get("/v1/settlement")).text)) == 3


async def test_settle_endpoint_changes_settled_amount(client: httpx.AsyncClient) -> None:
    await _three(client)
    await client.post("/admin/settlement/settle", json={"request_id": "s1", "amount": 400})
    rows = _rows((await client.get("/v1/settlement")).text)
    assert rows[0]["amount"] == "400"
