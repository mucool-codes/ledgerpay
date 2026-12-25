"""Redis cache for API-key lookups (key hash -> merchant context), 60 seconds by default.

Only successful lookups are cached. A wrong key is never stored, so an attacker cannot fill
Redis with junk and a freshly issued key works at once. Revoking a key deletes its entry in
the same request that revokes it, so a revoked key stops working immediately, not after the TTL.

If Redis is down every method degrades to "not cached": requests then read PostgreSQL.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass

from redis.asyncio import Redis

from libs.common.logging import get_logger

log = get_logger("payments_api.authcache")


@dataclass(frozen=True)
class CachedKey:
    merchant_id: str
    merchant_name: str
    merchant_status: str
    key_id: str
    mode: str
    rate_limit_rps: int | None
    rate_limit_burst: int | None


class AuthCache:
    def __init__(self, redis: Redis, ttl_seconds: int) -> None:
        self._redis = redis
        self._ttl = ttl_seconds

    @staticmethod
    def _name(key_hash: str) -> str:
        return f"lp:auth:{key_hash}"

    async def get(self, key_hash: str) -> CachedKey | None:
        try:
            raw = await self._redis.get(self._name(key_hash))
        except Exception as exc:
            log.warning("auth_cache_unavailable", op="get", error=type(exc).__name__)
            return None
        return CachedKey(**json.loads(raw)) if raw else None

    async def put(self, key_hash: str, value: CachedKey) -> None:
        try:
            await self._redis.set(self._name(key_hash), json.dumps(asdict(value)), ex=self._ttl)
        except Exception as exc:
            log.warning("auth_cache_unavailable", op="put", error=type(exc).__name__)

    async def invalidate(self, key_hash: str) -> bool:
        """Drop an entry. Returns False if Redis could not be reached (entry may linger)."""
        try:
            await self._redis.delete(self._name(key_hash))
        except Exception as exc:
            log.error("auth_cache_invalidate_failed", error=type(exc).__name__)
            return False
        return True
