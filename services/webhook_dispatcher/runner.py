"""Kafka side of the dispatcher: two consumer loops and a producer.

* Main loop reads ``payments.events.v1``. Partitions are processed concurrently, messages of
  one partition strictly one after another, so one payment's events go out in order. Offsets
  are committed after every message in the batch has been delivered and recorded.
* Retry loop reads ``webhooks.retry.v1`` into a delay queue and delivers each message when it
  is due (see scheduler.py for the offset rule).
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime

from aiokafka import AIOKafkaConsumer, AIOKafkaProducer, ConsumerRecord, TopicPartition
from aiokafka.structs import OffsetAndMetadata

from libs.common.logging import get_logger
from libs.events import topics
from services.webhook_dispatcher.deliver import Deliverer
from services.webhook_dispatcher.messages import RetryMessage
from services.webhook_dispatcher.scheduler import DelayQueue, _Item

log = get_logger("webhook_dispatcher")

# A member that dies mid-join holds up the group for this long; the library default is 5 min.
REBALANCE_TIMEOUT_MS = 30_000
MAX_CONCURRENT_RETRIES = 20
MAX_WAITING_RETRIES = 10_000  # stop reading ahead beyond this many waiting messages


class KafkaProducer:
    def __init__(self, bootstrap: str) -> None:
        self._p = AIOKafkaProducer(bootstrap_servers=bootstrap, acks="all", enable_idempotence=True)

    async def start(self) -> None:
        await self._p.start()

    async def stop(self) -> None:
        await self._p.stop()

    async def send(self, topic: str, key: bytes, value: bytes) -> None:
        await self._p.send_and_wait(topic, value=value, key=key)


async def run_main_consumer(
    deliverer: Deliverer,
    bootstrap: str,
    group: str,
    stop: asyncio.Event,
    topic: str = topics.PAYMENTS_EVENTS,
) -> None:
    consumer = AIOKafkaConsumer(
        topic,
        bootstrap_servers=bootstrap,
        group_id=group,
        enable_auto_commit=False,
        rebalance_timeout_ms=REBALANCE_TIMEOUT_MS,
        auto_offset_reset="earliest",
    )
    await consumer.start()
    try:
        while not stop.is_set():
            batch = await consumer.getmany(timeout_ms=500, max_records=200)
            if not batch:
                continue
            await asyncio.gather(*(_process_partition(deliverer, recs) for recs in batch.values()))
            await consumer.commit(
                {tp: OffsetAndMetadata(recs[-1].offset + 1, "") for tp, recs in batch.items()}
            )
    finally:
        await consumer.stop()


async def _process_partition(
    deliverer: Deliverer, records: list[ConsumerRecord[bytes, bytes]]
) -> None:
    for rec in records:
        try:
            assert rec.value is not None
            await deliverer.handle_payment_event(rec.value)
        except Exception:
            # Do not skip it: raising leaves the offset uncommitted and stops the process, which
            # restarts and reads the message again. A temporary fault (database down) heals; a
            # permanently bad message shows up as a restart loop with its position in the log.
            log.exception("event_processing_failed", topic=rec.topic, offset=rec.offset)
            raise


async def run_retry_consumer(
    deliverer: Deliverer,
    bootstrap: str,
    group: str,
    stop: asyncio.Event,
    topic: str = topics.WEBHOOKS_RETRY,
) -> None:
    consumer = AIOKafkaConsumer(
        topic,
        bootstrap_servers=bootstrap,
        group_id=f"{group}-retry",
        enable_auto_commit=False,
        rebalance_timeout_ms=REBALANCE_TIMEOUT_MS,
        auto_offset_reset="earliest",
    )
    await consumer.start()
    queue: DelayQueue[RetryMessage] = DelayQueue()
    sem = asyncio.Semaphore(MAX_CONCURRENT_RETRIES)
    last_committed: dict[tuple[str, int], int] = {}
    try:
        while not stop.is_set():
            wait = queue.seconds_until_next(time.time())
            timeout_ms = 500 if wait is None else int(min(wait, 0.5) * 1000)
            if len(queue) >= MAX_WAITING_RETRIES:
                timeout_ms = 200
                batch = {}
            else:
                batch = await consumer.getmany(timeout_ms=max(timeout_ms, 1), max_records=200)
            for tp, recs in batch.items():
                for rec in recs:
                    assert rec.value is not None
                    try:
                        msg = RetryMessage.model_validate_json(rec.value)
                    except ValueError:
                        log.error("retry_message_unparseable", offset=rec.offset)
                        queue.skip((tp.topic, tp.partition), rec.offset)
                        continue
                    queue.add(
                        (tp.topic, tp.partition), rec.offset, msg.next_attempt_at.timestamp(), msg
                    )
            due = queue.pop_due(datetime.now(UTC).timestamp())

            async def work(item: _Item[RetryMessage]) -> None:
                async with sem:
                    await deliverer.handle_retry(item.payload)
                queue.done(item)

            if due:
                await asyncio.gather(*(work(i) for i in due))
            positions = queue.commit_positions()
            to_commit = {
                TopicPartition(t, p): OffsetAndMetadata(o, "")
                for (t, p), o in positions.items()
                if last_committed.get((t, p)) != o
            }
            if to_commit:
                await consumer.commit(to_commit)
                for (t, p), o in positions.items():
                    last_committed[(t, p)] = o
    finally:
        await consumer.stop()


async def run_until_stopped(
    tasks: list[asyncio.Task[None]], stop: asyncio.Event, grace_seconds: float = 20
) -> None:
    """Wait for ``stop``, then let in-flight work finish. If a consumer dies first, stop the
    other one and raise, so the process exits and Docker restarts it. Waiting only for ``stop``
    would leave a process that looks alive and delivers nothing."""
    stopping = asyncio.create_task(stop.wait())
    await asyncio.wait([stopping, *tasks], return_when=asyncio.FIRST_COMPLETED)
    stop.set()
    await stopping
    _, pending = await asyncio.wait(tasks, timeout=grace_seconds)
    for t in pending:
        t.cancel()
    results = await asyncio.gather(*tasks, return_exceptions=True)
    for r in results:
        if isinstance(r, Exception):
            raise r
