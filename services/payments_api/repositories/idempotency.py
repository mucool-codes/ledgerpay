"""SQL for payments.idempotency_keys. Each function is one statement.

``locked_until`` is also the owner's proof of ownership (a fencing token). Every claim sets a new
value, and an owner may only change the row while the value is still the one it was given.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True)
class KeyRow:
    request_hash: str
    status: str
    response_code: int | None
    response_body: dict[str, Any] | None
    expired: bool  # locked_until has passed


async def try_insert(
    session: AsyncSession, merchant_id: str, key: str, request_hash: str, lock_seconds: int
) -> datetime | None:
    """INSERT ... ON CONFLICT DO NOTHING: exactly one concurrent caller gets the token."""
    row = await session.execute(
        text(
            "INSERT INTO payments.idempotency_keys"
            " (merchant_id, key, request_hash, status, locked_until)"
            " VALUES (:m, :k, :h, 'in_progress', now() + make_interval(secs => :s))"
            " ON CONFLICT (merchant_id, key) DO NOTHING RETURNING locked_until"
        ),
        {"m": merchant_id, "k": key, "h": request_hash, "s": lock_seconds},
    )
    return row.scalar()


async def get(session: AsyncSession, merchant_id: str, key: str) -> KeyRow | None:
    row = (
        await session.execute(
            text(
                "SELECT request_hash, status, response_code, response_body,"
                " COALESCE(locked_until <= now(), true) FROM payments.idempotency_keys"
                " WHERE merchant_id = :m AND key = :k"
            ),
            {"m": merchant_id, "k": key},
        )
    ).first()
    return None if row is None else KeyRow(*row)


async def take_over(
    session: AsyncSession, merchant_id: str, key: str, lock_seconds: int
) -> tuple[datetime, dict[str, Any] | None] | None:
    """Re-lock a key whose owner seems dead. Returns None if someone else got it first,
    otherwise the new token and the saved resume marker (if there is one)."""
    row = (
        await session.execute(
            text(
                "UPDATE payments.idempotency_keys"
                " SET locked_until = now() + make_interval(secs => :s)"
                " WHERE merchant_id = :m AND key = :k AND status = 'in_progress'"
                " AND locked_until <= now() RETURNING locked_until, response_body"
            ),
            {"m": merchant_id, "k": key, "s": lock_seconds},
        )
    ).first()
    return None if row is None else (row[0], row[1])


async def save_marker(
    session: AsyncSession, merchant_id: str, key: str, token: datetime, marker: dict[str, Any]
) -> bool:
    """False: the key has another owner now, or is finished."""
    row = await session.execute(
        text(
            "UPDATE payments.idempotency_keys SET response_body = CAST(:b AS JSONB)"
            " WHERE merchant_id = :m AND key = :k AND status = 'in_progress'"
            " AND locked_until = :t RETURNING 1"
        ),
        {"m": merchant_id, "k": key, "t": token, "b": json.dumps(marker)},
    )
    return row.first() is not None


async def complete(
    session: AsyncSession,
    merchant_id: str,
    key: str,
    token: datetime,
    code: int,
    body: dict[str, Any],
) -> bool:
    """False: the key has another owner now, or is finished."""
    row = await session.execute(
        text(
            "UPDATE payments.idempotency_keys SET status = 'completed', response_code = :c,"
            " response_body = CAST(:b AS JSONB), locked_until = NULL"
            " WHERE merchant_id = :m AND key = :k AND status = 'in_progress'"
            " AND locked_until = :t RETURNING 1"
        ),
        {"m": merchant_id, "k": key, "t": token, "c": code, "b": json.dumps(body)},
    )
    return row.first() is not None


async def release(session: AsyncSession, merchant_id: str, key: str, token: datetime) -> None:
    """Not when a resume marker is there: then a payment exists, even if the request that saved it
    never heard that its commit worked. The key stays locked and a retry finishes that payment."""
    await session.execute(
        text(
            "DELETE FROM payments.idempotency_keys WHERE merchant_id = :m AND key = :k"
            " AND status = 'in_progress' AND locked_until = :t AND response_body IS NULL"
        ),
        {"m": merchant_id, "k": key, "t": token},
    )
