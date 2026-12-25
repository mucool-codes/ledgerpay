"""The connection pool: a dropped database connection heals, and a busy one is not re-checked."""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.ext.asyncio import AsyncEngine

import libs.common.db as db
from libs.common.config import get_settings
from services.payments_api.settings import ApiSettings

pytestmark = pytest.mark.integration


async def _use(engine: AsyncEngine, n: int = 3) -> set[int]:
    """Use ``n`` connections at once, so the pool really holds that many. Returns server pids."""

    async def one() -> int:
        async with engine.connect() as c:
            pid = int((await c.execute(text("SELECT pg_backend_pid()"))).scalar_one())
            await asyncio.sleep(0.05)
            return pid

    return set(await asyncio.gather(*(one() for _ in range(n))))


async def _drop(admin: AsyncEngine, pids: set[int]) -> None:
    """What a database restart or fail-over does to a client: every connection is cut."""
    async with admin.connect() as c:
        for pid in pids:
            await c.execute(text("SELECT pg_terminate_backend(:p)"), {"p": pid})
    await asyncio.sleep(0.2)


async def test_idle_connections_that_died_are_replaced_without_an_error(
    migrated_url: str, engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(db, "PING_AFTER_IDLE_SECONDS", 0.1)
    ours = db.make_engine(migrated_url)
    try:
        before = await _use(ours)
        await _drop(engine, before)
        after = await _use(ours)  # no exception: the callers never notice
        assert len(after) == 3 and not after & before
    finally:
        await ours.dispose()


async def test_connections_that_die_while_busy_fail_once_and_then_heal(
    migrated_url: str, engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The price of not checking a connection used a moment ago: one request can fail. It must
    not take the others with it, or keep failing."""
    monkeypatch.setattr(db, "PING_AFTER_IDLE_SECONDS", 60)
    ours = db.make_engine(migrated_url)
    try:
        before = await _use(ours)
        await _drop(engine, before)
        with pytest.raises(DBAPIError):
            await _use(ours, 1)
        after = await _use(ours)
        assert len(after) == 3 and not after & before
    finally:
        await ours.dispose()


async def test_the_pool_never_opens_more_than_its_size(migrated_url: str) -> None:
    ours = db.make_engine(migrated_url)
    size = get_settings().db_pool_size
    try:
        assert len(await _use(ours, size * 3)) == size
    finally:
        await ours.dispose()


async def test_waiting_for_a_connection_gives_up_long_before_the_idempotency_lock_runs_out(
    migrated_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert db.POOL_WAIT_SECONDS * 3 < ApiSettings().idempotency_lock_seconds
    monkeypatch.setattr(db, "POOL_WAIT_SECONDS", 0.1)
    ours = db.make_engine(migrated_url)
    held = [await ours.connect() for _ in range(get_settings().db_pool_size)]
    try:
        with pytest.raises(PoolTimeout):
            await ours.connect()
    finally:
        for c in held:
            await c.close()
        await ours.dispose()
