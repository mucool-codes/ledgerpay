"""Background loops that measure state instead of counting actions.

Each number is measured by a service *other* than the one it accuses. If the relay measured the
outbox lag, a dead relay would take its own alarm down with it, so the API measures it. For the
same reason the relay, not the dispatcher, measures how far the dispatcher is behind.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable, Callable

from aiokafka import AIOKafkaConsumer, TopicPartition
from aiokafka.admin import AIOKafkaAdminClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from libs.common.logging import get_logger
from libs.common.telemetry.metrics import CONSUMER_LAG, OUTBOX_LAG, PAYMENTS

log = get_logger("telemetry")

STATUSES = (
    "created",
    "authorized",
    "captured",
    "partially_refunded",
    "refunded",
    "failed",
    "voided",
)


async def sample_outbox_lag(sessions: async_sessionmaker[AsyncSession]) -> None:
    try:
        async with sessions() as s:
            age = (
                await s.execute(
                    # The partial index on unpublished rows is ordered by seq: reads one row.
                    text(
                        "SELECT extract(epoch FROM clock_timestamp() - created_at)"
                        " FROM payments.outbox WHERE published_at IS NULL ORDER BY seq LIMIT 1"
                    )
                )
            ).scalar_one_or_none()
    except Exception:
        OUTBOX_LAG.set(math.nan)  # a gap in the graph is honest; the last good value is not
        raise
    OUTBOX_LAG.set(max(0.0, float(age or 0)))


async def sample_payments(sessions: async_sessionmaker[AsyncSession]) -> None:
    """Counts every payment, so its cost grows with the table. That is why it runs less often."""
    try:
        async with sessions() as s:
            found = await s.execute(
                text("SELECT status, count(*) FROM payments.payments GROUP BY status")
            )
            counts = {str(status): int(n) for status, n in found}
    except Exception:
        for status in STATUSES:
            PAYMENTS.labels(status).set(math.nan)
        raise
    for status in STATUSES:
        PAYMENTS.labels(status).set(counts.get(status, 0))


class ConsumerLagSampler:
    """Lag = newest offset minus committed offset, summed over the topic's partitions.

    The retry consumer commits only up to its lowest unfinished message, so on the retry topic
    this number includes messages that are simply waiting for their next attempt.
    """

    def __init__(self, bootstrap: str, group_topics: list[tuple[str, str]]) -> None:
        self._bootstrap = bootstrap
        self._pairs = group_topics
        self._admin: AIOKafkaAdminClient | None = None
        self._consumer: AIOKafkaConsumer | None = None

    async def sample(self) -> None:
        try:
            await self._sample()
        except Exception:
            for group, topic in self._pairs:
                CONSUMER_LAG.labels(group, topic).set(math.nan)
            await self.close()  # reconnect from scratch next time
            raise

    async def _sample(self) -> None:
        if self._admin is None or self._consumer is None:
            self._admin = AIOKafkaAdminClient(bootstrap_servers=self._bootstrap)
            await self._admin.start()
            # No group id: this consumer only asks for offsets and never joins a group.
            self._consumer = AIOKafkaConsumer(bootstrap_servers=self._bootstrap)
            await self._consumer.start()
        described = await self._admin.describe_topics([t for _, t in self._pairs])
        parts = {
            d["topic"]: [TopicPartition(d["topic"], p["partition"]) for p in d["partitions"]]
            for d in described
        }
        for group, topic in self._pairs:
            tps = parts[topic]
            newest = await self._consumer.end_offsets(tps)
            oldest = await self._consumer.beginning_offsets(tps)
            committed = await self._admin.list_consumer_group_offsets(group, partitions=tps)
            lag = 0
            for tp in tps:
                done = committed[tp].offset if tp in committed else -1
                lag += newest[tp] - max(done, oldest[tp])  # -1 = the group never committed
            CONSUMER_LAG.labels(group, topic).set(max(0, lag))

    async def close(self) -> None:
        admin, consumer = self._admin, self._consumer
        self._admin = self._consumer = None
        closers = [admin.close] if admin is not None else []
        closers += [consumer.stop] if consumer is not None else []
        for close in closers:
            try:
                await close()
            except Exception as exc:
                log.debug("sampler_close_failed", error=type(exc).__name__)


async def every(seconds: float, sample: Callable[[], Awaitable[None]]) -> None:
    """Run ``sample`` forever. Measuring must never break the service being measured, so a
    failure is logged and tried again. Stop it by cancelling the task."""
    while True:
        try:
            await sample()
        except Exception as exc:
            log.warning("sample_failed", error=type(exc).__name__)
        await asyncio.sleep(seconds)
