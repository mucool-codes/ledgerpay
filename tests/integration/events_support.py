"""Helpers for the events tests: insert outbox rows and merchants the way the API will."""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from libs.common.crypto import encrypt_secret
from libs.common.ids import new_id
from libs.events.schemas import EventType, PaymentData


def payment_payload(
    payment_id: str, merchant_id: str, status: str, amount: int = 50_000
) -> dict[str, Any]:
    captured = amount if status in ("captured", "partially_refunded", "refunded") else 0
    return PaymentData(
        payment_id=payment_id,
        merchant_id=merchant_id,
        amount=amount,
        currency="INR",
        status=status,
        captured_amount=captured,
        refunded_amount=0,
    ).model_dump(mode="json")


async def make_webhook_merchant(
    engine: AsyncEngine,
    secrets_key: str,
    url: str | None = "https://merchant.test/hook",
    secret: str = "whsec_test",  # noqa: S107,
) -> str:
    mid = new_id("merchant")
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO payments.merchants (id, name, webhook_url, webhook_secret_encrypted)"
                " VALUES (:id, 'M', :url, :sec)"
            ),
            {"id": mid, "url": url, "sec": encrypt_secret(secret, secrets_key) if url else None},
        )
    return mid


async def insert_outbox(
    engine: AsyncEngine,
    payment_id: str,
    merchant_id: str,
    status_events: list[tuple[EventType, str]],
) -> list[str]:
    """Insert one outbox row per (event_type, payment_status), each in its own transaction,
    like successive API calls on one payment. Returns the event ids in insert order."""
    ids = []
    for et, status in status_events:
        eid = new_id("event")
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO payments.outbox (id, aggregate_id, event_type, payload)"
                    " VALUES (:id, :agg, :et, CAST(:p AS jsonb))"
                ),
                {
                    "id": eid,
                    "agg": payment_id,
                    "et": et.value,
                    "p": json.dumps(payment_payload(payment_id, merchant_id, status)),
                },
            )
        ids.append(eid)
    return ids


async def approve_any_url(url: str) -> list[str]:
    """Stands in for the SSRF check: test hosts such as merchant.test do not resolve."""
    return ["203.0.113.10"]


LIFECYCLE = [
    (EventType.PAYMENT_CREATED, "created"),
    (EventType.PAYMENT_AUTHORIZED, "authorized"),
    (EventType.PAYMENT_CAPTURED, "captured"),
]
