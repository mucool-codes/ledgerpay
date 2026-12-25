"""After capture, refund and void commit, the bank is told, once per action."""

from __future__ import annotations

import pytest

from tests.integration.payments_api.conftest import FakeAcquirer, Merchant

pytestmark = pytest.mark.integration


async def test_capture_refund_and_void_are_reported_with_stable_ids(
    merchant: Merchant, acquirer: FakeAcquirer
) -> None:
    pid = await merchant.authorized_payment(50_000)
    assert (await merchant.capture(pid, amount=40_000, idem="c1")).status_code == 200
    assert (await merchant.capture(pid, amount=40_000, idem="c1")).status_code == 200  # replay
    r = await merchant.refund(pid, 10_000)
    assert r.status_code == 201
    voided = await merchant.authorized_payment(1_000)
    assert (await merchant.void(voided)).status_code == 200

    assert acquirer.reports[0] == (
        "capture",
        f"cap_{pid}",
        {
            "authorization_request_id": pid,
            "amount": 40_000,
            "payment_id": pid,
            "merchant_id": merchant.id,
        },
    )
    assert acquirer.reports[1][0] == "refund" and acquirer.reports[1][1] == f"rep_{r.json()['id']}"
    assert acquirer.reports[1][2]["amount"] == 10_000
    assert acquirer.reports[2] == ("void", f"void_{voided}", {"authorization_request_id": voided})
    assert len(acquirer.reports) == 3  # the replayed capture reported nothing


async def test_rejected_or_lost_report_does_not_fail_the_capture(
    merchant: Merchant, acquirer: FakeAcquirer
) -> None:
    acquirer.report_fails = True
    pid = await merchant.authorized_payment()
    r = await merchant.capture(pid)
    assert r.status_code == 200 and r.json()["status"] == "captured"
