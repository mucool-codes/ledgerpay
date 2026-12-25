"""One place that builds the Redis client, so production and tests use the same settings."""

from __future__ import annotations

from redis.asyncio import BlockingConnectionPool, Redis


def make_redis(url: str, timeout_seconds: float, max_connections: int = 100) -> Redis:
    """A client that never stalls a request for long and never errors just because it is busy.

    ``BlockingConnectionPool`` makes a caller wait (up to the timeout) for a free connection
    instead of raising "too many connections", which the limiter would treat as an outage and
    fail open exactly when traffic is highest.
    """
    pool = BlockingConnectionPool.from_url(
        url,
        max_connections=max_connections,
        timeout=timeout_seconds,
        socket_timeout=timeout_seconds,
        socket_connect_timeout=timeout_seconds,
    )
    return Redis(connection_pool=pool)
