"""API-key and admin-key authentication."""

from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from services.payments_api.authcache import AuthCache, CachedKey
from services.payments_api.errors import ApiError


@dataclass(frozen=True)
class MerchantContext:
    id: str
    name: str
    mode: str
    key_id: str
    # Per-merchant rate-limit override; None means "use the platform default".
    rate_limit_rps: int | None = None
    rate_limit_burst: int | None = None


def hash_key(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def new_api_key(mode: str) -> tuple[str, str]:
    """Return (full key, prefix). The full key is shown once; only its hash is stored."""
    full = f"lp_{mode}_{secrets.token_urlsafe(24)}"
    return full, full[:12]


def bearer_token(authorization: str | None) -> str:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise ApiError(
            401,
            "authentication_error",
            "missing_api_key",
            "Send 'Authorization: Bearer <api_key>'.",
        )
    return authorization[7:].strip()


async def authenticate_merchant(
    factory: async_sessionmaker[AsyncSession],
    authorization: str | None,
    cache: AuthCache | None = None,
) -> MerchantContext:
    token = bearer_token(authorization)
    key_hash = hash_key(token)
    entry = await cache.get(key_hash) if cache is not None else None
    if entry is None:
        entry = await _load_key(factory, key_hash)
        if entry is None:
            raise ApiError(401, "authentication_error", "invalid_api_key", "Invalid API key.")
        if cache is not None:
            await cache.put(key_hash, entry)
    if entry.merchant_status != "active":
        raise ApiError(403, "permission_error", "merchant_suspended", "This merchant is suspended.")
    return MerchantContext(
        id=entry.merchant_id,
        name=entry.merchant_name,
        mode=entry.mode,
        key_id=entry.key_id,
        rate_limit_rps=entry.rate_limit_rps,
        rate_limit_burst=entry.rate_limit_burst,
    )


async def _load_key(factory: async_sessionmaker[AsyncSession], key_hash: str) -> CachedKey | None:
    """The key's row from PostgreSQL, or None if unknown or revoked."""
    async with factory() as s:
        row = (
            await s.execute(
                text(
                    "SELECT m.id, m.name, m.status, k.id, k.mode, m.rate_limit_rps,"
                    " m.rate_limit_burst FROM payments.api_keys k"
                    " JOIN payments.merchants m ON m.id = k.merchant_id"
                    " WHERE k.key_hash = :h AND k.revoked_at IS NULL"
                ),
                {"h": key_hash},
            )
        ).first()
    return None if row is None else CachedKey(*row)


def require_admin(authorization: str | None, admin_key: str) -> None:
    token = bearer_token(authorization)
    if not hmac.compare_digest(token.encode(), admin_key.encode()):
        raise ApiError(401, "authentication_error", "invalid_admin_key", "Invalid admin key.")
