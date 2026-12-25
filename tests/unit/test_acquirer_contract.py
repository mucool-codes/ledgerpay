"""Our HTTP client against the real mock acquirer app: both sides agree on the contract."""

from __future__ import annotations

import csv
import io

import httpx
import pytest

from services.mock_acquirer.app import create_app
from services.mock_acquirer.config import AcquirerConfig
from services.payments_api.acquirer import AcquirerRejected, HttpAcquirer


async def test_client_and_mock_acquirer_agree_from_authorize_to_settlement() -> None:
    bank = httpx.ASGITransport(app=create_app(AcquirerConfig(seed=1)))
    acq = HttpAcquirer("http://bank", timeout=5.0)
    await acq._client.aclose()
    acq._client = httpx.AsyncClient(base_url="http://bank", transport=bank)
    try:
        assert await acq.lookup("pay_1") is None
        approved = await acq.authorize("pay_1", 50_000, "INR", "pay_1", "mer_1")
        assert approved.status == "approved" and approved.acquirer_ref
        assert await acq.lookup("pay_1") == approved

        def body(amount: int) -> dict[str, object]:
            return {
                "authorization_request_id": "pay_1",
                "amount": amount,
                "payment_id": "pay_1",
                "merchant_id": "mer_1",
            }

        for _ in range(2):  # the second round is a retry with the same ids: no double count
            await acq.report("capture", "cap_pay_1", body(40_000))
            await acq.report("refund", "rep_ref_1", body(10_000))
        with pytest.raises(AcquirerRejected):
            await acq.report("void", "void_pay_1", {"authorization_request_id": "pay_1"})

        await acq.authorize("pay_2", 700, "INR", "pay_2", "mer_1")
        await acq.report("void", "void_pay_2", {"authorization_request_id": "pay_2"})

        text = (await acq._client.get("/v1/settlement")).text
        rows = {r["payment_id"]: r for r in csv.DictReader(io.StringIO(text))}
        assert rows["pay_1"]["merchant_id"] == "mer_1"
        assert rows["pay_1"]["captured_amount"] == "40000"
        assert rows["pay_1"]["refunded_amount"] == "10000"
        assert rows["pay_2"]["state"] == "voided"
    finally:
        await acq.aclose()
