"""Delivery log and re-send. The API never talks to Kafka: a re-send is one outbox row, which
the relay publishes and the webhook dispatcher acts on (agreed with the Events thread)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from services.payments_api.auth import MerchantContext
from services.payments_api.errors import conflict, not_found
from services.payments_api.repositories import payments as repo
from services.payments_api.services.idempotency import ApiResult, Idempotency

RESEND_EVENT_TYPE = "webhook.resend"


class WebhookService:
    def __init__(self, factory: async_sessionmaker[AsyncSession], idem: Idempotency) -> None:
        self._factory = factory
        self._idem = idem

    async def list_deliveries(
        self,
        merchant: MerchantContext,
        *,
        event_id: str | None,
        status: str | None,
        cursor: str | None,
        limit: int,
    ) -> dict[str, Any]:
        """Every attempt, newest first. ``is_latest`` marks the attempt that is the event's
        current state (the highest attempt number for its event)."""
        async with self._factory() as s:
            rows = (
                await s.execute(
                    text(
                        "SELECT id, event_id, attempt, status, response_code, latency_ms,"
                        " next_attempt_at, created_at, attempt = max_attempt AS is_latest FROM ("
                        "  SELECT d.*, MAX(attempt) OVER (PARTITION BY event_id) AS max_attempt"
                        "  FROM webhooks.webhook_deliveries d WHERE merchant_id = :m) x"
                        " WHERE (CAST(:e AS TEXT) IS NULL OR event_id = :e)"
                        " AND (CAST(:st AS TEXT) IS NULL OR status = :st)"
                        " AND (CAST(:c AS TEXT) IS NULL OR id < :c)"
                        " ORDER BY id DESC LIMIT :n"
                    ),
                    {"m": merchant.id, "e": event_id, "st": status, "c": cursor, "n": limit + 1},
                )
            ).all()
        page = rows[:limit]
        return {
            "object": "list",
            "data": [
                {
                    "id": r[0],
                    "event_id": r[1],
                    "attempt": r[2],
                    "status": r[3],
                    "response_code": r[4],
                    "latency_ms": r[5],
                    "next_attempt_at": r[6].astimezone(UTC).isoformat() if r[6] else None,
                    "created_at": r[7].astimezone(UTC).isoformat(),
                    "is_latest": r[8],
                }
                for r in page
            ],
            "has_more": len(rows) > limit,
            "next_cursor": page[-1][0] if len(rows) > limit else None,
        }

    async def retry(
        self, merchant: MerchantContext, key: str, req_hash: str, delivery_id: str
    ) -> ApiResult:
        async def work(s: AsyncSession) -> ApiResult:
            row = (
                await s.execute(
                    text(
                        "SELECT event_id FROM webhooks.webhook_deliveries"
                        " WHERE id = :i AND merchant_id = :m"
                    ),
                    {"i": delivery_id, "m": merchant.id},
                )
            ).first()
            if row is None:
                raise not_found("webhook_delivery")
            event_id = row[0]
            latest = (
                await s.execute(
                    text(
                        "SELECT status FROM webhooks.webhook_deliveries WHERE event_id = :e"
                        " ORDER BY attempt DESC LIMIT 1"
                    ),
                    {"e": event_id},
                )
            ).scalar_one()
            if latest != "dead_lettered":
                raise conflict("not_dead_lettered", "Only a dead-lettered event can be re-sent.")
            aggregate = (
                await s.execute(
                    text("SELECT aggregate_id FROM payments.outbox WHERE id = :e"), {"e": event_id}
                )
            ).scalar_one_or_none()
            if aggregate is None:
                raise not_found("event")
            outbox_id = repo.add_outbox(
                s,
                aggregate,
                RESEND_EVENT_TYPE,
                {"event_id": event_id, "requested_at": datetime.now(UTC).isoformat()},
            )
            await s.flush()
            return ApiResult(
                202,
                {
                    "object": "webhook_resend",
                    "event_id": event_id,
                    "status": "retry_scheduled",
                    "outbox_id": outbox_id,
                },
            )

        return await self._idem.run(merchant.id, key, req_hash, work)
