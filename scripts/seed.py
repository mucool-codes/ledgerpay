"""Seed local development data: platform ledger accounts and two test merchants.

Idempotent: safe to run on every ``make up``. The API keys below are fixed, public,
development-only values so load scripts and docs can use them. They are never valid anywhere
real, and production never runs this script.
"""

from __future__ import annotations

import asyncio
import hashlib

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from libs.common.config import get_settings
from libs.common.crypto import encrypt_secret

PLATFORM_ACCOUNTS = [
    ("customer_funds_receivable", "debit"),
    ("gateway_fee_revenue", "credit"),
    ("refunds_payable", "credit"),
    ("acquirer_settlement", "debit"),
    ("rounding", "credit"),
]

MERCHANTS = [
    (
        "mer_SEED0000000000000000000001",
        "Test Merchant A",
        "lp_test_dev_merchant_a_key",
        "whsec_dev_a",
    ),
    (
        "mer_SEED0000000000000000000002",
        "Test Merchant B",
        "lp_test_dev_merchant_b_key",
        "whsec_dev_b",
    ),
]


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


async def seed(url: str, secrets_key: str) -> None:
    engine = create_async_engine(url)
    async with engine.begin() as conn:
        for kind, side in PLATFORM_ACCOUNTS:
            await conn.execute(
                text(
                    "INSERT INTO payments.ledger_accounts (id, owner_type, type, normal_side)"
                    " VALUES (:id, 'platform', :t, :s) ON CONFLICT DO NOTHING"
                ),
                {"id": f"acc_PLATFORM_{kind.upper()}", "t": kind, "s": side},
            )
        for n, (mid, name, api_key, secret) in enumerate(MERCHANTS, start=1):
            stored_secret = encrypt_secret(secret, secrets_key) if secrets_key else None
            await conn.execute(
                text(
                    "INSERT INTO payments.merchants (id, name, webhook_url, webhook_secret_encrypted)"
                    " VALUES (:id, :n, :u, :s) ON CONFLICT DO NOTHING"
                ),
                {
                    "id": mid,
                    "n": name,
                    "u": f"http://merchant-server:900{n}/webhook",
                    "s": stored_secret,
                },
            )
            await conn.execute(
                text(
                    "INSERT INTO payments.api_keys (id, merchant_id, key_prefix, key_hash, mode)"
                    " VALUES (:id, :m, :p, :h, 'test') ON CONFLICT DO NOTHING"
                ),
                {"id": f"key_SEED{n:022d}", "m": mid, "p": api_key[:12], "h": sha256_hex(api_key)},
            )
            await conn.execute(
                text(
                    "INSERT INTO payments.ledger_accounts (id, owner_type, owner_id, type, normal_side)"
                    " VALUES (:id, 'merchant', :m, 'merchant_payable', 'credit') ON CONFLICT DO NOTHING"
                ),
                {"id": f"acc_SEED{n:022d}", "m": mid},
            )
    await engine.dispose()


if __name__ == "__main__":
    s = get_settings()
    asyncio.run(seed(s.database_url, s.secrets_key))
    print("seeded: 2 test merchants, platform ledger accounts")
