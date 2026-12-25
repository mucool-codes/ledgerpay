"""SQL for payments.idempotency_keys. Each function is one statement."""

from __future__ import annotations

import json
from dataclasses import dataclass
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
) -> bool:
    """INSERT ... ON CONFLICT DO NOTHING: exactly one concurrent caller gets True."""
    row = await session.execute(
        text(
            "INSERT INTO payments.idempotency_keys"
            " (merchant_id, key, request_hash, status, locked_until)"
            " VALUES (:m, :k, :h, 'in_progress', now() + make_interval(secs => :s))"
            " ON CONFLICT (merchant_id, key) DO NOTHING RETURNING 1"
        ),
        {"m": merchant_id, "k": key, "h": request_hash, "s": lock_seconds},
    )
    return row.first() is not None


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
) -> dict[str, Any] | None | bool:
    """Re-lock a key whose owner died. Returns False if someone else got it first, otherwise
    the saved resume marker (or None)."""
    row = (
        await session.execute(
            text(
                "UPDATE payments.idempotency_keys"
                " SET locked_until = now() + make_interval(secs => :s)"
                " WHERE merchant_id = :m AND key = :k AND status = 'in_progress'"
                " AND locked_until <= now() RETURNING response_body"
            ),
            {"m": merchant_id, "k": key, "s": lock_seconds},
        )
    ).first()
    return False if row is None else row[0]


async def save_marker(
    session: AsyncSession, merchant_id: str, key: str, marker: dict[str, Any]
) -> None:
    await session.execute(
        text(
            "UPDATE payments.idempotency_keys SET response_body = CAST(:b AS JSONB)"
            " WHERE merchant_id = :m AND key = :k AND status = 'in_progress'"
        ),
        {"m": merchant_id, "k": key, "b": json.dumps(marker)},
    )


async def complete(
    session: AsyncSession, merchant_id: str, key: str, code: int, body: dict[str, Any]
) -> None:
    await session.execute(
        text(
            "UPDATE payments.idempotency_keys SET status = 'completed', response_code = :c,"
            " response_body = CAST(:b AS JSONB), locked_until = NULL"
            " WHERE merchant_id = :m AND key = :k"
        ),
        {"m": merchant_id, "k": key, "c": code, "b": json.dumps(body)},
    )


async def release(session: AsyncSession, merchant_id: str, key: str) -> None:
    await session.execute(
        text(
            "DELETE FROM payments.idempotency_keys"
            " WHERE merchant_id = :m AND key = :k AND status = 'in_progress'"
        ),
        {"m": merchant_id, "k": key},
    )
