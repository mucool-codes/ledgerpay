"""No report to the bank is ever lost: outage, lost answer, crash after commit, many senders."""

from __future__ import annotations

import asyncio
import csv
import io
import random
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from libs.common.db import make_session_factory
from services.mock_acquirer.app import create_app as create_bank
from services.mock_acquirer.config import AcquirerConfig
from services.payments_api.acquirer import AcquirerRejected, HttpAcquirer
from services.payments_api.container import Container, build_container
from services.payments_api.main import create_app
from tests.integration.payments_api.conftest import FakeAcquirer, Merchant, new_merchant, rows

pytestmark = pytest.mark.integration


async def _make_due(engine: AsyncEngine, merchant_id: str) -> None:
    """Skip the wait before the next attempt."""
    async with engine.begin() as c:
        await c.execute(
            text(
                "UPDATE payments.acquirer_reports r SET next_attempt_at = now() - interval '1 day'"
                " FROM payments.payments p WHERE p.id = r.payment_id AND p.merchant_id = :m"
                " AND r.delivered_at IS NULL AND r.rejected_at IS NULL"
            ),
            {"m": merchant_id},
        )


async def _reports(engine: AsyncEngine, merchant_id: str) -> list[tuple[Any, ...]]:
    """(kind, delivered, rejected, attempts), oldest first."""
    found = await rows(
        engine,
        "SELECT r.kind, r.delivered_at IS NOT NULL, r.rejected_at IS NOT NULL, r.attempts"
        " FROM payments.acquirer_reports r JOIN payments.payments p ON p.id = r.payment_id"
        " WHERE p.merchant_id = :m ORDER BY r.seq",
        m=merchant_id,
    )
    return [tuple(r) for r in found]


async def test_a_report_sent_at_once_is_not_sent_again(
    merchant: Merchant, acquirer: FakeAcquirer, container: Container, api_engine: AsyncEngine
) -> None:
    pid = await merchant.captured_payment()
    assert await _reports(api_engine, merchant.id) == [("capture", True, False, 1)]
    await container.reports.send_due()
    assert [r[1] for r in acquirer.reports].count(f"cap_{pid}") == 1


async def test_after_an_outage_the_job_sends_the_capture_before_its_refunds(
    merchant: Merchant, acquirer: FakeAcquirer, container: Container, api_engine: AsyncEngine
) -> None:
    acquirer.report_fails = True
    pid = await merchant.captured_payment(50_000)
    refunds = [(await merchant.refund(pid, 1_000)).json()["id"] for _ in range(2)]
    # The refunds were not even tried: the bank would refuse them before the capture.
    assert await _reports(api_engine, merchant.id) == [
        ("capture", False, False, 1),
        ("refund", False, False, 0),
        ("refund", False, False, 0),
    ]
    await _make_due(api_engine, merchant.id)
    assert await container.reports.send_due() == 0  # still down: one try, then it stops
    acquirer.report_fails = False
    acquirer.reports.clear()
    await _make_due(api_engine, merchant.id)
    await container.reports.send_due()
    sent = [r for r in acquirer.reports if r[2]["authorization_request_id"] == pid]
    assert [r[1] for r in sent] == [f"cap_{pid}", *(f"rep_{r}" for r in refunds)]
    assert sent[0][2] == {
        "authorization_request_id": pid,
        "amount": 50_000,
        "payment_id": pid,
        "merchant_id": merchant.id,
    }
    assert all(delivered for _, delivered, _, _ in await _reports(api_engine, merchant.id))


async def test_a_crash_between_commit_and_report_loses_nothing(
    merchant: Merchant,
    acquirer: FakeAcquirer,
    container: Container,
    api_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pid = await merchant.authorized_payment()

    async def never_reached(_: str) -> None:
        """The process is gone right after the commit, so the send never happens."""

    with monkeypatch.context() as m:
        m.setattr(container.reports, "send_now", never_reached)
        await merchant.capture(pid)
    assert acquirer.reports == []
    assert (await merchant.get(pid))["status"] == "captured"

    # A new process, sharing nothing with the old one but the database.
    fresh = build_container(
        container.settings, api_engine, make_session_factory(api_engine), acquirer
    )
    await _make_due(api_engine, merchant.id)
    await fresh.reports.send_due()
    assert [r[1] for r in acquirer.reports if r[1].endswith(pid)] == [f"cap_{pid}"]


async def test_a_rolled_back_capture_leaves_no_report(
    merchant: Merchant, acquirer: FakeAcquirer, api_engine: AsyncEngine
) -> None:
    pid = await merchant.authorized_payment(1_000)
    assert (await merchant.capture(pid, 1_001)).status_code == 422
    assert await _reports(api_engine, merchant.id) == [] and acquirer.reports == []


async def test_several_instances_share_the_backlog_without_sending_twice(
    merchant: Merchant, acquirer: FakeAcquirer, container: Container, api_engine: AsyncEngine
) -> None:
    acquirer.report_fails = True
    pids = [await merchant.captured_payment(1_000) for _ in range(20)]
    acquirer.report_fails = False
    acquirer.reports.clear()
    await _make_due(api_engine, merchant.id)
    await asyncio.gather(*[container.reports.send_due() for _ in range(5)])
    sent = [r[1] for r in acquirer.reports if r[1][4:] in pids]
    assert sorted(sent) == sorted(f"cap_{p}" for p in pids)


async def test_a_refused_report_is_kept_for_a_person_and_not_retried(
    merchant: Merchant,
    acquirer: FakeAcquirer,
    container: Container,
    api_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def refuse(*_: Any) -> None:
        raise AcquirerRejected("acquirer refused capture: 409")

    monkeypatch.setattr(acquirer, "report", refuse)
    pid = await merchant.authorized_payment()
    assert (await merchant.capture(pid)).status_code == 200  # the money moved all the same
    await _make_due(api_engine, merchant.id)
    await container.reports.send_due()
    assert await _reports(api_engine, merchant.id) == [("capture", False, True, 1)]


class FlakyLine(httpx.AsyncBaseTransport):
    """The network to the bank. Reports are sometimes lost on the way there, and sometimes the
    bank acts on them but its answer is lost on the way back."""

    def __init__(self, bank: httpx.ASGITransport, rng: random.Random) -> None:
        self.bank, self.rng, self.flaky = bank, rng, True

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        is_report = request.url.path in ("/v1/captures", "/v1/refunds", "/v1/voids")
        fate = self.rng.random() if self.flaky and is_report else 1.0
        if fate < 0.3:
            raise httpx.ConnectError("lost on the way there")
        response = await self.bank.handle_async_request(request)
        if fate < 0.6:
            raise httpx.ReadTimeout("answer lost on the way back")
        return response


async def test_the_settlement_file_matches_after_a_flaky_run_against_the_real_mock_bank(
    container: Container, api_engine: AsyncEngine
) -> None:
    rng = random.Random(7)  # noqa: S311 - reproducible test data, not security
    line = FlakyLine(httpx.ASGITransport(app=create_bank(AcquirerConfig(seed=1))), rng)
    bank = HttpAcquirer("http://bank", timeout=5.0, attempts=1)
    await bank.aclose()
    bank._client = httpx.AsyncClient(base_url="http://bank", transport=line)
    c = build_container(container.settings, api_engine, container.factory, bank)
    transport = httpx.ASGITransport(app=create_app(c))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        merchant = await new_merchant(client)
        pids: list[str] = []
        for _ in range(200):
            op = rng.choice(["create", "capture", "void", "refund", "refund"])
            if op == "create" or not pids:
                pids.append((await merchant.create_payment(rng.randint(100, 9_000))).json()["id"])
            elif op == "capture":
                await merchant.capture(rng.choice(pids), rng.choice([None, 100]))
            elif op == "void":
                await merchant.void(rng.choice(pids))
            else:
                await merchant.refund(rng.choice(pids), rng.choice([None, 10, 50]))

    async def bank_view() -> dict[str, tuple[int, int, bool]]:
        body = (await bank._client.get("/v1/settlement")).text
        return {
            r["payment_id"]: (
                int(r["captured_amount"]),
                int(r["refunded_amount"]),
                r["state"] == "voided",
            )
            for r in csv.DictReader(io.StringIO(body))
        }

    ours = {
        r[0]: (r[1], r[2], r[3])
        for r in await rows(
            api_engine,
            "SELECT id, captured_amount, refunded_amount, status = 'voided'"
            " FROM payments.payments WHERE merchant_id = :m AND acquirer_ref IS NOT NULL",
            m=merchant.id,
        )
    }
    assert await bank_view() != ours  # the lost reports really do show as mismatches

    line.flaky = False
    await _make_due(api_engine, merchant.id)
    await c.reports.send_due()
    assert await bank_view() == ours  # nothing missing, and nothing counted twice
    assert all(done for _, done, _, _ in await _reports(api_engine, merchant.id))
    await bank.aclose()
