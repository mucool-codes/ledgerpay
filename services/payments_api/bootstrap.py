"""Idempotent startup data: platform ledger accounts and the reserved admin-scope merchant."""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from libs.ledger.store import ensure_platform_accounts
from services.payments_api.services.merchants import PLATFORM_SCOPE


async def ensure_platform(factory: async_sessionmaker[AsyncSession]) -> None:
    async with factory() as s, s.begin():
        await ensure_platform_accounts(s)
        await s.execute(
            text(
                "INSERT INTO payments.merchants (id, name, status)"
                " VALUES (:id, 'Ledgerpay platform (admin scope)', 'suspended')"
                " ON CONFLICT DO NOTHING"
            ),
            {"id": PLATFORM_SCOPE},
        )
