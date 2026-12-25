"""Integration fixtures: a real PostgreSQL 16, migrated with Alembic.

Set TEST_DATABASE_URL (postgresql+asyncpg://...) to use an existing empty database;
otherwise Testcontainers starts postgres:16 (needs Docker). Likewise TEST_REDIS_URL
(redis://host:port/0) for Redis; otherwise Testcontainers starts redis:7.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Iterator

import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from libs.common.ids import new_id


@pytest.fixture(scope="session")
def database_url() -> Iterator[str]:
    url = os.environ.get("TEST_DATABASE_URL")
    if url:
        yield url
        return
    from testcontainers.postgres import PostgresContainer

    with PostgresContainer("postgres:16", driver="asyncpg") as pg:
        yield pg.get_connection_url()


@pytest.fixture(scope="session")
def redis_url() -> Iterator[str]:
    url = os.environ.get("TEST_REDIS_URL")
    if url:
        yield url
        return
    from testcontainers.redis import RedisContainer

    with RedisContainer("redis:7") as r:
        yield f"redis://{r.get_container_host_ip()}:{r.get_exposed_port(6379)}/0"


def _alembic(url: str) -> Config:
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    return cfg


@pytest.fixture(scope="session")
def migrated_url(database_url: str) -> Iterator[str]:
    cfg = _alembic(database_url)
    command.upgrade(cfg, "head")
    yield database_url
    command.downgrade(cfg, "base")


@pytest_asyncio.fixture(scope="session")
async def engine(migrated_url: str) -> AsyncIterator[AsyncEngine]:
    eng = create_async_engine(migrated_url)
    yield eng
    await eng.dispose()


@pytest_asyncio.fixture
async def conn(engine: AsyncEngine) -> AsyncIterator[AsyncConnection]:
    async with engine.connect() as c:
        yield c


async def make_merchant(conn: AsyncConnection) -> str:
    mid = new_id("merchant")
    await conn.execute(
        text("INSERT INTO payments.merchants (id, name) VALUES (:id, 'Test Merchant')"), {"id": mid}
    )
    return mid


async def make_payment(
    conn: AsyncConnection, merchant_id: str, amount: int = 50_000, status: str = "created"
) -> str:
    pid = new_id("payment")
    await conn.execute(
        text(
            "INSERT INTO payments.payments (id, merchant_id, amount, status)"
            " VALUES (:id, :m, :a, :s)"
        ),
        {"id": pid, "m": merchant_id, "a": amount, "s": status},
    )
    return pid


async def make_account(conn: AsyncConnection, merchant_id: str, type_: str, side: str) -> str:
    aid = new_id("ledger_account")
    await conn.execute(
        text(
            "INSERT INTO payments.ledger_accounts (id, owner_type, owner_id, type, normal_side)"
            " VALUES (:id, 'merchant', :m, :t, :s)"
        ),
        {"id": aid, "m": merchant_id, "t": type_, "s": side},
    )
    return aid
