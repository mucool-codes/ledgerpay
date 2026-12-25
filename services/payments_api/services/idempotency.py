"""The idempotency contract (spec section "Idempotency contract").

1. First request with a key: insert an in_progress row, do the work, store the response.
2. Same key, same request, completed: replay the stored response (Idempotent-Replayed: true).
3. Same key, still in progress: 409 idempotency_in_progress.
4. Same key, different request: 422 idempotency_key_reused.
5. A request that died leaves the key locked until locked_until; afterwards a retry takes over.

The claim and the work are separate database transactions on purpose: the claim must be
visible to other requests immediately, while the work must commit (or vanish) as one unit,
together with the "completed" mark.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from libs.common.crypto import decrypt_secret, encrypt_secret
from services.payments_api.errors import ApiError
from services.payments_api.repositories import idempotency as repo

SessionFactory = async_sessionmaker[AsyncSession]


@dataclass(frozen=True)
class ApiResult:
    status_code: int
    body: dict[str, Any]
    replayed: bool = False


def request_hash(method: str, path: str, body: Any) -> str:
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(f"{method}\n{path}\n{canonical}".encode()).hexdigest()


@dataclass
class Claim:
    """Result of claiming a key. Exactly one of ``replay`` / ``owned`` is meaningful."""

    replay: ApiResult | None = None
    owned: bool = False
    resume: dict[str, Any] | None = None  # marker left by a dead owner


class Idempotency:
    def __init__(self, factory: SessionFactory, lock_seconds: int, secrets_key: str) -> None:
        self._factory = factory
        self._lock_seconds = lock_seconds
        self._secrets_key = secrets_key

    # -- sensitive responses (new API keys, webhook secrets) are stored encrypted ------------
    def _seal(self, body: dict[str, Any], sensitive: bool) -> dict[str, Any]:
        if not sensitive:
            return body
        return {"sealed": encrypt_secret(json.dumps(body), self._secrets_key)}

    def _unseal(self, body: dict[str, Any]) -> dict[str, Any]:
        if set(body) == {"sealed"}:
            return dict(json.loads(decrypt_secret(body["sealed"], self._secrets_key)))
        return body

    async def claim(self, merchant_id: str, key: str, req_hash: str) -> Claim:
        for _ in range(5):  # the row can vanish between statements (released); look again
            async with self._factory() as s, s.begin():
                if await repo.try_insert(s, merchant_id, key, req_hash, self._lock_seconds):
                    return Claim(owned=True)
                row = await repo.get(s, merchant_id, key)
                if row is None:
                    continue
                if row.request_hash != req_hash:
                    raise ApiError(
                        422,
                        "invalid_request_error",
                        "idempotency_key_reused",
                        "This Idempotency-Key was already used with a different request.",
                    )
                if row.status == "completed":
                    assert row.response_code is not None and row.response_body is not None
                    return Claim(
                        replay=ApiResult(row.response_code, self._unseal(row.response_body), True)
                    )
                if row.expired:
                    taken = await repo.take_over(s, merchant_id, key, self._lock_seconds)
                    if taken is not False:
                        return Claim(owned=True, resume=taken or None)  # type: ignore[arg-type]
                raise ApiError(
                    409,
                    "conflict_error",
                    "idempotency_in_progress",
                    "A request with this Idempotency-Key is still in progress. Retry shortly.",
                )
        raise ApiError(409, "conflict_error", "idempotency_in_progress", "Retry shortly.")

    async def save_marker(
        self, session: AsyncSession, merchant_id: str, key: str, marker: dict[str, Any]
    ) -> None:
        await repo.save_marker(session, merchant_id, key, marker)

    async def complete(
        self,
        session: AsyncSession,
        merchant_id: str,
        key: str,
        result: ApiResult,
        sensitive: bool = False,
    ) -> None:
        await repo.complete(
            session, merchant_id, key, result.status_code, self._seal(result.body, sensitive)
        )

    async def release(self, merchant_id: str, key: str) -> None:
        async with self._factory() as s, s.begin():
            await repo.release(s, merchant_id, key)

    async def run(
        self,
        merchant_id: str,
        key: str,
        req_hash: str,
        work: Callable[[AsyncSession], Awaitable[ApiResult]],
        *,
        sensitive: bool = False,
    ) -> ApiResult:
        """Claim, then run ``work`` and mark the key completed in one transaction.

        If ``work`` raises, its transaction rolls back (nothing half done) and the key is
        released, so the client can retry the same key.
        """
        claim = await self.claim(merchant_id, key, req_hash)
        if claim.replay is not None:
            return claim.replay
        try:
            async with self._factory() as s, s.begin():
                result = await work(s)
                await self.complete(s, merchant_id, key, result, sensitive)
        except Exception:
            await self.release(merchant_id, key)
            raise
        return result
