"""Outbox relay: move rows from ``payments.outbox`` to Kafka, in order per payment.

One ``relay_once`` call is one database transaction: lock a batch of unpublished rows, publish
them, wait for Kafka to acknowledge every one, then set ``published_at``. If anything fails
before the commit, nothing is marked and the whole batch is published again later. That
duplicate is expected; consumers de-duplicate on ``event_id``.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from libs.common.logging import get_logger
from libs.events import topics
from libs.events.schemas import DATA_MODELS, EventEnvelope, EventType

log = get_logger("outbox_relay")

# Rows for one payment must reach Kafka in `seq` order even with SKIP LOCKED and several
# relays. Plain SKIP LOCKED lets relay B skip a row that relay A holds and take that
# payment's *next* row. The NOT EXISTS makes a row eligible only when no earlier unpublished
# row of the same payment exists. A row that another relay holds is still unpublished (its
# published_at commits with the lock release), so it blocks its successors.
SELECT_BATCH = text(
    """
    SELECT o.id, o.seq, o.aggregate_id, o.event_type, o.payload, o.created_at, o.traceparent
    FROM payments.outbox o
    WHERE o.published_at IS NULL
      AND NOT EXISTS (
            SELECT 1 FROM payments.outbox earlier
            WHERE earlier.aggregate_id = o.aggregate_id
              AND earlier.published_at IS NULL
              AND earlier.seq < o.seq)
    ORDER BY o.seq
    LIMIT :batch_size
    FOR UPDATE OF o SKIP LOCKED
    """
)

MARK_PUBLISHED = text(
    "UPDATE payments.outbox SET published_at = now() WHERE id = ANY(:ids) AND published_at IS NULL"
)


@dataclass(frozen=True)
class OutboxRow:
    id: str
    seq: int
    aggregate_id: str
    event_type: str
    payload: dict[str, Any]
    created_at: datetime
    traceparent: str | None = None


class Publisher(Protocol):
    async def publish_batch(self, topic: str, messages: list[tuple[bytes, bytes]]) -> None:
        """Send (key, value) pairs and return only after Kafka acknowledged all of them."""


class InvalidOutboxRow(ValueError):
    pass


def encode_event(row: OutboxRow) -> tuple[bytes, bytes]:
    """Return the Kafka (key, value) for a row. Key = payment id keeps one payment on one
    partition. Known event types are validated against the versioned schema; other types
    (for example ``webhook.resend``, an internal instruction to the dispatcher) pass through."""
    try:
        known = EventType(row.event_type)
    except ValueError:
        known = None
    if known is not None:
        try:
            DATA_MODELS[known].model_validate(row.payload)
            envelope = EventEnvelope(
                event_id=row.id,
                event_type=known,
                occurred_at=row.created_at,
                data=row.payload,
                traceparent=row.traceparent,
            )
        except ValueError as exc:
            raise InvalidOutboxRow(f"{row.id}: {exc}") from exc
        value = envelope.model_dump_json().encode()
    else:
        doc: dict[str, Any] = {
            "event_id": row.id,
            "event_type": row.event_type,
            "version": 1,
            "occurred_at": row.created_at.isoformat(),
            "data": row.payload,
        }
        if row.traceparent is not None:
            doc["traceparent"] = row.traceparent
        value = json.dumps(doc, separators=(",", ":")).encode()
    return row.aggregate_id.encode(), value


async def relay_once(
    sessions: async_sessionmaker[AsyncSession],
    publisher: Publisher,
    *,
    batch_size: int = 100,
    topic: str = topics.PAYMENTS_EVENTS,
) -> int:
    """Publish one batch. Returns the number of rows marked published."""
    async with sessions() as session, session.begin():
        result = await session.execute(SELECT_BATCH, {"batch_size": batch_size})
        rows = [OutboxRow(**dict(r._mapping)) for r in result]
        if not rows:
            return 0
        sendable: list[OutboxRow] = []
        messages: list[tuple[bytes, bytes]] = []
        for row in rows:
            try:
                messages.append(encode_event(row))
            except InvalidOutboxRow as exc:
                # Leave it unpublished (and visible) rather than silently dropping money events.
                log.error("outbox_row_invalid", outbox_id=row.id, error=str(exc))
                continue
            sendable.append(row)
        if not sendable:
            return 0
        await publisher.publish_batch(topic, messages)
        await session.execute(MARK_PUBLISHED, {"ids": [r.id for r in sendable]})
        return len(sendable)


async def run_relay(
    sessions: async_sessionmaker[AsyncSession],
    publisher: Publisher,
    stop: asyncio.Event,
    *,
    batch_size: int = 100,
    poll_interval: float = 0.2,
    topic: str = topics.PAYMENTS_EVENTS,
) -> None:
    """Loop until ``stop`` is set. A batch in flight is finished first (graceful shutdown)."""
    while not stop.is_set():
        try:
            published = await relay_once(sessions, publisher, batch_size=batch_size, topic=topic)
        except Exception:
            log.exception("relay_batch_failed")
            published = 0
            await _sleep_or_stop(stop, 1.0)
            continue
        if published == 0:
            await _sleep_or_stop(stop, poll_interval)


async def _sleep_or_stop(stop: asyncio.Event, seconds: float) -> None:
    try:
        await asyncio.wait_for(stop.wait(), timeout=seconds)
    except TimeoutError:
        pass
