"""The HTTP acquirer client: same request id on every retry, 404 means 'never seen'."""

from __future__ import annotations

import httpx
import pytest

from services.payments_api.acquirer import AcquirerUnavailable, HttpAcquirer


def _client(handler: httpx.MockTransport, attempts: int = 2) -> HttpAcquirer:
    acq = HttpAcquirer("http://acquirer", timeout=1.0, attempts=attempts)
    acq._client = httpx.AsyncClient(base_url="http://acquirer", transport=handler)
    return acq


async def test_retry_reuses_the_request_id_and_returns_the_second_answer() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["X-Acquirer-Request-Id"])
        if len(seen) == 1:
            raise httpx.ReadTimeout("slow bank")
        return httpx.Response(200, json={"status": "approved", "acquirer_ref": "acq_1"})

    result = await _client(httpx.MockTransport(handler)).authorize("pay_X", 500, "INR")
    assert result.status == "approved" and result.acquirer_ref == "acq_1"
    assert seen == ["pay_X", "pay_X"]


async def test_gives_up_after_the_attempts_are_used() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    with pytest.raises(AcquirerUnavailable):
        await _client(httpx.MockTransport(handler)).authorize("pay_X", 500, "INR")


async def test_decline_is_an_answer_not_an_error() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "declined", "reason": "card_declined"})

    result = await _client(httpx.MockTransport(handler)).authorize("pay_X", 500, "INR")
    assert (result.status, result.reason) == ("declined", "card_declined")


async def test_lookup_404_means_never_seen() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    assert await _client(httpx.MockTransport(handler)).lookup("pay_X") is None


async def test_report_sends_the_action_id_and_treats_a_refusal_as_final() -> None:
    from services.payments_api.acquirer import AcquirerRejected

    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, request.headers["X-Acquirer-Request-Id"]))
        return httpx.Response(200 if request.url.path == "/v1/captures" else 409, json={})

    acq = _client(httpx.MockTransport(handler))
    await acq.report("capture", "cap_pay_X", {"authorization_request_id": "pay_X", "amount": 5})
    with pytest.raises(AcquirerRejected):
        await acq.report("void", "void_pay_X", {"authorization_request_id": "pay_X"})
    assert seen == [("/v1/captures", "cap_pay_X"), ("/v1/voids", "void_pay_X")]
