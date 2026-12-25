"""API-key and admin-key authentication."""

from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from services.payments_api.errors import ApiError


@dataclass(frozen=True)
class MerchantContext:
    id: str
    name: str
    mode: str
    key_id: str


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
    factory: async_sessionmaker[AsyncSession], authorization: str | None
) -> MerchantContext:
    token = bearer_token(authorization)
    async with factory() as s:
        row = (
            await s.execute(
                text(
                    "SELECT m.id, m.name, k.mode, k.id, m.status, k.revoked_at IS NOT NULL"
                    " FROM payments.api_keys k JOIN payments.merchants m ON m.id = k.merchant_id"
                    " WHERE k.key_hash = :h"
                ),
                {"h": hash_key(token)},
            )
        ).first()
    if row is None or row[5]:
        raise ApiError(401, "authentication_error", "invalid_api_key", "Invalid API key.")
    if row[4] != "active":
        raise ApiError(403, "permission_error", "merchant_suspended", "This merchant is suspended.")
    return MerchantContext(id=row[0], name=row[1], mode=row[2], key_id=row[3])


def require_admin(authorization: str | None, admin_key: str) -> None:
    token = bearer_token(authorization)
    if not hmac.compare_digest(token.encode(), admin_key.encode()):
        raise ApiError(401, "authentication_error", "invalid_admin_key", "Invalid admin key.")
