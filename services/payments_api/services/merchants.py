"""Admin operations: create a merchant (with its ledger account) and issue API keys."""

from __future__ import annotations

import secrets
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from libs.common.crypto import encrypt_secret
from libs.common.ids import new_id
from libs.common.netguard import UnsafeWebhookUrl, check_webhook_url
from libs.ledger import store as ledger
from services.payments_api.auth import hash_key, new_api_key
from services.payments_api.authcache import AuthCache
from services.payments_api.errors import ApiError, invalid_request, not_found
from services.payments_api.models import ApiKey, Merchant
from services.payments_api.services.idempotency import ApiResult, Idempotency

# Admin writes need an idempotency scope, but the idempotency table is keyed by merchant.
# They use this reserved, suspended "merchant", created at startup by bootstrap.
PLATFORM_SCOPE = "mer_PLATFORM000000000000000000"


class MerchantService:
    def __init__(
        self,
        factory: Any,
        idem: Idempotency,
        secrets_key: str,
        *,
        auth_cache: AuthCache | None = None,
        allow_private_urls: bool = False,
    ) -> None:
        self._factory = factory
        self._idem = idem
        self._secrets_key = secrets_key
        self._auth_cache = auth_cache
        self._allow_private_urls = allow_private_urls

    def _need_secrets_key(self) -> None:
        if not self._secrets_key:
            raise ApiError(
                500, "api_error", "secrets_key_missing", "LEDGERPAY_SECRETS_KEY is not configured."
            )

    async def create_merchant(
        self, key: str, req_hash: str, name: str, webhook_url: str | None
    ) -> ApiResult:
        self._need_secrets_key()
        if webhook_url is not None:
            try:
                await check_webhook_url(
                    webhook_url, allow_private=self._allow_private_urls, must_resolve=False
                )
            except UnsafeWebhookUrl as exc:
                raise invalid_request("invalid_webhook_url", f"webhook_url: {exc}") from exc

        async def work(s: AsyncSession) -> ApiResult:
            merchant_id = new_id("merchant")
            webhook_secret = "whsec_" + secrets.token_urlsafe(24)
            s.add(
                Merchant(
                    id=merchant_id,
                    name=name,
                    webhook_url=webhook_url,
                    webhook_secret_encrypted=encrypt_secret(webhook_secret, self._secrets_key),
                    status="active",
                )
            )
            await s.flush()
            account_id = await ledger.create_merchant_account(s, merchant_id)
            return ApiResult(
                201,
                {
                    "id": merchant_id,
                    "object": "merchant",
                    "name": name,
                    "webhook_url": webhook_url,
                    "webhook_secret": webhook_secret,  # shown once
                    "status": "active",
                    "ledger_account_id": account_id,
                },
            )

        return await self._idem.run(PLATFORM_SCOPE, key, req_hash, work, sensitive=True)

    async def create_api_key(
        self, key: str, req_hash: str, merchant_id: str, mode: str
    ) -> ApiResult:
        self._need_secrets_key()

        async def work(s: AsyncSession) -> ApiResult:
            found = (
                await s.execute(select(Merchant.id).where(Merchant.id == merchant_id))
            ).scalar_one_or_none()
            if found is None:
                raise not_found("merchant")
            full, prefix = new_api_key(mode)
            key_id = new_id("api_key")
            s.add(
                ApiKey(
                    id=key_id,
                    merchant_id=merchant_id,
                    key_prefix=prefix,
                    key_hash=hash_key(full),
                    mode=mode,
                )
            )
            return ApiResult(
                201,
                {
                    "id": key_id,
                    "object": "api_key",
                    "merchant_id": merchant_id,
                    "mode": mode,
                    "key_prefix": prefix,
                    "key": full,  # shown once; only its SHA-256 is stored
                },
            )

        return await self._idem.run(PLATFORM_SCOPE, key, req_hash, work, sensitive=True)

    async def revoke_api_key(self, merchant_id: str, key_id: str) -> dict[str, Any]:
        """Revoke a key. Naturally idempotent: revoking twice leaves it revoked.

        The database row is updated first and committed, then the cached lookup is deleted, so
        the very next request with this key misses the cache, reads the revoked row and gets 401.
        """
        async with self._factory() as s, s.begin():
            row = (
                await s.execute(
                    text(
                        "UPDATE payments.api_keys SET revoked_at = COALESCE(revoked_at, now())"
                        " WHERE id = :k AND merchant_id = :m RETURNING key_hash, revoked_at"
                    ),
                    {"k": key_id, "m": merchant_id},
                )
            ).first()
        if row is None:
            raise not_found("api_key")
        cache_cleared = await self._auth_cache.invalidate(row[0]) if self._auth_cache else True
        return {
            "id": key_id,
            "object": "api_key",
            "merchant_id": merchant_id,
            "revoked_at": row[1].isoformat(),
            # False means Redis was unreachable: a cached copy may serve for up to the cache TTL.
            "cache_invalidated": cache_cleared,
        }
