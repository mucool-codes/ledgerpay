"""Async SQLAlchemy engine and session helpers."""

from __future__ import annotations

import time
from typing import Any

from sqlalchemy import event
from sqlalchemy.exc import InvalidatePoolError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from libs.common.config import get_settings

# A connection used within this many seconds is trusted; an older one is checked first.
PING_AFTER_IDLE_SECONDS = 1.0
# How long a request may wait for a free connection. Far below the 30-second idempotency lock, so a
# busy server says "try again" instead of finishing work whose lock has run out.
POOL_WAIT_SECONDS = 5.0


def make_engine(url: str | None = None) -> AsyncEngine:
    """A pool of fixed size. ``max_overflow=0`` because an overflow connection is closed as soon
    as it is returned, so a busy service would keep paying to open new ones."""
    settings = get_settings()
    engine = create_async_engine(
        url or settings.database_url,
        pool_size=settings.db_pool_size,
        max_overflow=0,
        pool_timeout=POOL_WAIT_SECONDS,
    )
    _ping_idle_connections(engine)
    return engine


def _ping_idle_connections(engine: AsyncEngine) -> None:
    """Replace a dead connection before a request uses it, without checking a busy one.

    SQLAlchemy's own ``pool_pre_ping`` checks on every checkout, and with asyncpg each check is
    three round trips (BEGIN, an empty query, ROLLBACK). A connection that worked a moment ago
    is almost certainly alive. If one does break while busy, that statement fails, SQLAlchemy
    empties the pool, and the next request gets a new connection.
    """
    sync = engine.sync_engine

    @event.listens_for(sync, "checkin")
    def _returned(_connection: Any, record: Any) -> None:
        record.info["last_used"] = time.monotonic()

    @event.listens_for(sync, "checkout")
    def _taken(connection: Any, record: Any, _proxy: Any) -> None:
        last_used = record.info.get("last_used")
        if last_used is None or time.monotonic() - last_used < PING_AFTER_IDLE_SECONDS:
            return
        try:
            sync.dialect.do_ping(connection)
        except Exception as exc:
            # Tells the pool to drop every connection as old as this one and try a new one.
            raise InvalidatePoolError() from exc


def make_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    # READ COMMITTED (the Postgres default) plus explicit row locks (ADR 003).
    return async_sessionmaker(engine, expire_on_commit=False)
