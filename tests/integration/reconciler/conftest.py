"""Fixtures for reconciler tests.

Each test gets its own empty database (made from the migrations), because the reconciler
looks at *every* payment in the database and other tests' payments would be noise. The
payments API and the real mock bank run in-process against it.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
import pytest_asyncio
import structlog
from alembic import command
from cryptography.fernet import Fernet
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from libs.common.db import make_session_factory
from libs.common.ids import new_ulid
from services.mock_acquirer.app import create_app as create_bank_app
from services.mock_acquirer.config import AcquirerConfig
from services.payments_api.acquirer import HttpAcquirer
from services.payments_api.bootstrap import ensure_platform
from services.payments_api.container import Container, build_container
from services.payments_api.main import create_app
from services.payments_api.resilience import CircuitBreaker
from services.payments_api.settings import ApiSettings
from tests.integration.conftest import _alembic
from tests.integration.payments_api.conftest import ADMIN_KEY, Merchant, new_merchant


@pytest_asyncio.fixture
async def recon_engine(database_url: str) -> AsyncIterator[AsyncEngine]:
    name = f"recon_{new_ulid().lower()}"
    admin = create_async_engine(database_url, isolation_level="AUTOCOMMIT")
    async with admin.connect() as c:
        await c.execute(text(f'CREATE DATABASE "{name}"'))
    url = make_url(database_url).set(database=name).render_as_string(hide_password=False)
    # Alembic runs its own event loop, so it gets its own thread.
    await asyncio.to_thread(command.upgrade, _alembic(url), "head")
    engine = create_async_engine(url, pool_size=10)
    yield engine
    await engine.dispose()
    async with admin.connect() as c:
        await c.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
    await admin.dispose()


@dataclass
class World:
    """A payments API, a real mock bank, and one merchant, all on a private database."""

    engine: AsyncEngine
    client: httpx.AsyncClient
    bank_client: httpx.AsyncClient
    acquirer: HttpAcquirer
    merchant: Merchant

    async def settlement_csv(self) -> str:
        return str((await self.bank_client.get("/v1/settlement")).text)

    async def inject(self, kind: str, request_id: str, delta: int = 0) -> None:
        r = await self.bank_client.post(
            "/admin/settlement/inject",
            json={"kind": kind, "request_id": request_id, "delta": delta},
        )
        assert r.status_code == 200, r.text

    async def sql(self, statement: str, **params: Any) -> None:
        """Run SQL as a superuser with triggers off: how the tests corrupt the books."""
        async with self.engine.begin() as c:
            await c.execute(text("SET LOCAL session_replication_role = replica"))
            await c.execute(text(statement), params)


@pytest_asyncio.fixture
async def world(recon_engine: AsyncEngine) -> AsyncIterator[World]:
    bank_app = create_bank_app(AcquirerConfig())
    bank_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=bank_app), base_url="http://bank"
    )
    acquirer = HttpAcquirer("http://bank", timeout=5)
    await acquirer._client.aclose()
    acquirer._client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=bank_app), base_url="http://bank", timeout=5
    )
    settings = ApiSettings(
        admin_api_key=ADMIN_KEY,
        secrets_key=Fernet.generate_key().decode(),
        resolver_enabled=False,
        idempotency_lock_seconds=30,
    )
    factory = make_session_factory(recon_engine)
    await ensure_platform(factory)
    container: Container = build_container(
        settings, recon_engine, factory, acquirer, breaker=CircuitBreaker()
    )
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(container)),
        base_url="http://test",
        timeout=60,
    )
    merchant = await new_merchant(client)
    yield World(recon_engine, client, bank_client, acquirer, merchant)
    await client.aclose()
    await bank_client.aclose()
    await acquirer.aclose()


@pytest.fixture(autouse=True)
def _restore_logging() -> Iterator[None]:
    """The CLI sends logs to stderr by reconfiguring structlog; undo that after each test."""
    yield
    structlog.reset_defaults()
