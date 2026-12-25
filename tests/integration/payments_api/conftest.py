"""Fixtures for API tests: real PostgreSQL, the real app in-process, a scriptable fake bank."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from libs.common.db import make_session_factory
from libs.common.ids import new_ulid
from services.payments_api.acquirer import AcquirerResult, AcquirerUnavailable
from services.payments_api.bootstrap import ensure_platform
from services.payments_api.container import Container, build_container
from services.payments_api.main import create_app
from services.payments_api.settings import ApiSettings

ADMIN_KEY = "test-admin-key"


@dataclass
class FakeAcquirer:
    """A scriptable bank. Like the real mock acquirer it is idempotent on the request id."""

    mode: str = "approve"  # approve | decline | timeout | pending
    gate: asyncio.Event | None = None  # when set, authorize waits for it
    results: dict[str, AcquirerResult] = field(default_factory=dict)
    authorize_calls: list[str] = field(default_factory=list)
    reports: list[tuple[str, str, dict[str, Any]]] = field(default_factory=list)
    report_fails: bool = False
    entered: asyncio.Event = field(default_factory=asyncio.Event)  # set on the first authorize

    async def authorize(
        self,
        request_id: str,
        amount: int,
        currency: str,
        payment_id: str | None = None,
        merchant_id: str | None = None,
    ) -> AcquirerResult:
        self.authorize_calls.append(request_id)
        self.entered.set()
        if self.gate is not None:
            await self.gate.wait()
        if request_id in self.results:
            return self.results[request_id]
        if self.mode == "timeout":
            # The bank decided but the answer never reached us.
            self.results[request_id] = AcquirerResult("approved", f"acq_{request_id}")
            raise AcquirerUnavailable("timeout")
        if self.mode == "pending":
            return AcquirerResult("pending")
        result = (
            AcquirerResult("declined", None, "card_declined")
            if self.mode == "decline"
            else AcquirerResult("approved", f"acq_{request_id}")
        )
        self.results[request_id] = result
        return result

    async def report(self, kind: str, request_id: str, body: dict[str, Any]) -> None:
        self.reports.append((kind, request_id, body))
        if self.report_fails:
            raise AcquirerUnavailable("down")

    async def lookup(self, request_id: str) -> AcquirerResult | None:
        return self.results.get(request_id)


@pytest_asyncio.fixture(scope="session")
async def api_engine(migrated_url: str) -> AsyncIterator[AsyncEngine]:
    eng = create_async_engine(migrated_url, pool_size=40, max_overflow=40)
    yield eng
    await eng.dispose()


@pytest.fixture
def acquirer() -> FakeAcquirer:
    return FakeAcquirer()


@pytest_asyncio.fixture
async def container(api_engine: AsyncEngine, acquirer: FakeAcquirer) -> Container:
    settings = ApiSettings(
        admin_api_key=ADMIN_KEY,
        secrets_key=Fernet.generate_key().decode(),
        resolver_enabled=False,
        reports_enabled=False,
        idempotency_lock_seconds=30,
        max_requests_in_flight=10_000,  # tests here send 1,000 at once and count every answer
    )
    factory = make_session_factory(api_engine)
    await ensure_platform(factory)
    return build_container(settings, api_engine, factory, acquirer)


@pytest_asyncio.fixture
async def client(container: Container) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(container)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test", timeout=120) as c:
        yield c


class Merchant:
    def __init__(self, client: httpx.AsyncClient, merchant: dict[str, Any], key: str) -> None:
        self.client = client
        self.id: str = merchant["id"]
        self.webhook_secret: str = merchant["webhook_secret"]
        self.api_key = key

    def headers(self, idem: str | None = None) -> dict[str, str]:
        h = {"Authorization": f"Bearer {self.api_key}"}
        h["Idempotency-Key"] = idem or f"k-{new_ulid()}"
        return h

    async def create_payment(self, amount: int = 50_000, idem: str | None = None) -> httpx.Response:
        return await self.client.post(
            "/v1/payments", json={"amount": amount}, headers=self.headers(idem)
        )

    async def capture(
        self, payment_id: str, amount: int | None = None, idem: str | None = None
    ) -> httpx.Response:
        body = {} if amount is None else {"amount": amount}
        return await self.client.post(
            f"/v1/payments/{payment_id}/capture", json=body, headers=self.headers(idem)
        )

    async def refund(
        self, payment_id: str, amount: int | None = None, idem: str | None = None
    ) -> httpx.Response:
        body = {} if amount is None else {"amount": amount}
        return await self.client.post(
            f"/v1/payments/{payment_id}/refunds", json=body, headers=self.headers(idem)
        )

    async def void(self, payment_id: str) -> httpx.Response:
        return await self.client.post(f"/v1/payments/{payment_id}/void", headers=self.headers())

    async def get(self, payment_id: str) -> dict[str, Any]:
        r = await self.client.get(
            f"/v1/payments/{payment_id}", headers={"Authorization": f"Bearer {self.api_key}"}
        )
        assert r.status_code == 200, r.text
        body: dict[str, Any] = r.json()
        return body

    async def authorized_payment(self, amount: int = 50_000) -> str:
        r = await self.create_payment(amount)
        assert r.status_code == 201 and r.json()["status"] == "authorized", r.text
        return str(r.json()["id"])

    async def captured_payment(self, amount: int = 50_000) -> str:
        pid = await self.authorized_payment(amount)
        assert (await self.capture(pid)).status_code == 200
        return pid


async def new_merchant(client: httpx.AsyncClient, webhook_url: str | None = None) -> Merchant:
    admin = {"Authorization": f"Bearer {ADMIN_KEY}"}
    r = await client.post(
        "/v1/merchants",
        json={"name": "Test Merchant", "webhook_url": webhook_url},
        headers={**admin, "Idempotency-Key": f"m-{new_ulid()}"},
    )
    assert r.status_code == 201, r.text
    merchant = r.json()
    r = await client.post(
        f"/v1/merchants/{merchant['id']}/api_keys",
        json={"mode": "test"},
        headers={**admin, "Idempotency-Key": f"k-{new_ulid()}"},
    )
    assert r.status_code == 201, r.text
    return Merchant(client, merchant, r.json()["key"])


@pytest_asyncio.fixture
async def merchant(client: httpx.AsyncClient) -> Merchant:
    return await new_merchant(client)


async def scalar(engine: AsyncEngine, sql: str, **params: Any) -> Any:
    async with engine.connect() as c:
        return (await c.execute(text(sql), params)).scalar_one()


async def rows(engine: AsyncEngine, sql: str, **params: Any) -> list[Any]:
    async with engine.connect() as c:
        return list((await c.execute(text(sql), params)).all())
