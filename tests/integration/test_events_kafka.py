"""End to end against real PostgreSQL and real Kafka: outbox row -> relay -> Kafka ->
dispatcher -> (fake) merchant. Needs TEST_KAFKA_BOOTSTRAP (CI provides a broker; locally start
one). Only the merchant's HTTP server is faked. Retry waits are shortened to fractions of a
second so the whole 7-attempt ladder runs in a test; the real schedule is in backoff.py."""

from __future__ import annotations

import asyncio
import json
import os
import random
import uuid
from collections import defaultdict
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
from aiokafka import AIOKafkaConsumer
from aiokafka.admin import AIOKafkaAdminClient, NewTopic
from cryptography.fernet import Fernet
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from libs.common.ids import new_id
from services.outbox_relay.kafka import KafkaPublisher
from services.outbox_relay.relay import run_relay
from services.webhook_dispatcher.deliver import Deliverer
from services.webhook_dispatcher.runner import KafkaProducer, run_main_consumer, run_retry_consumer
from services.webhook_dispatcher.signing import SIGNATURE_HEADER, verify
from tests.integration.events_support import (
    LIFECYCLE,
    approve_any_url,
    insert_outbox,
    make_webhook_merchant,
)

BOOTSTRAP = os.environ.get("TEST_KAFKA_BOOTSTRAP")
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not BOOTSTRAP, reason="set TEST_KAFKA_BOOTSTRAP to run Kafka tests"),
]
SECRET = "whsec_e2e"  # noqa: S105
FAST_DELAYS = (0.2, 0.2, 0.3, 0.3, 0.4, 0.4)


@dataclass
class Topics:
    events: str
    retry: str
    dlq: str
    group: str


@dataclass
class Merchant:
    """Fake merchant server. ``down`` makes it answer 503; ``fail_rate`` fails randomly."""

    down: bool = False
    fail_rate: float = 0.0
    received: list[dict[str, object]] = field(default_factory=list)
    bad_signatures: int = 0
    rng: random.Random = field(default_factory=lambda: random.Random(7))  # noqa: S311

    def __call__(self, request: httpx.Request) -> httpx.Response:
        import time

        if not verify(SECRET, request.content, request.headers[SIGNATURE_HEADER], int(time.time())):
            self.bad_signatures += 1
            return httpx.Response(401)
        if self.down or self.rng.random() < self.fail_rate:
            return httpx.Response(503)
        self.received.append(json.loads(request.content))
        return httpx.Response(200)

    def effective(self) -> dict[str, list[str]]:
        """What a de-duplicating merchant ends up with: per payment, first copy of each event."""
        seen: set[str] = set()
        out: dict[str, list[str]] = defaultdict(list)
        for doc in self.received:
            eid = str(doc["event_id"])
            if eid not in seen:
                seen.add(eid)
                out[str(doc["data"]["payment_id"])].append(eid)  # type: ignore[index]
        return out


@pytest.fixture
async def topics_(engine: AsyncEngine) -> AsyncIterator[Topics]:
    suffix = uuid.uuid4().hex[:8]
    t = Topics(f"ev-{suffix}", f"retry-{suffix}", f"dlq-{suffix}", f"grp-{suffix}")
    admin = AIOKafkaAdminClient(bootstrap_servers=BOOTSTRAP)
    await admin.start()
    await admin.create_topics(
        [NewTopic(t.events, 6, 1), NewTopic(t.retry, 3, 1), NewTopic(t.dlq, 1, 1)]
    )
    await admin.close()
    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM webhooks.webhook_deliveries"))
        await conn.execute(text("DELETE FROM payments.outbox"))
    return_value = t
    yield return_value


class Stack:
    """Starts and stops (or abruptly kills) the relay and the dispatcher."""

    def __init__(self, engine: AsyncEngine, topics_: Topics, merchant: Merchant, key: str) -> None:
        self.engine, self.t, self.merchant, self.key = engine, topics_, merchant, key
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)
        self.tasks: dict[str, asyncio.Task[None]] = {}
        self.stops: dict[str, asyncio.Event] = {}
        self.cleanup: list[object] = []

    async def start_relay(self) -> None:
        pub = KafkaPublisher(BOOTSTRAP)  # type: ignore[arg-type]
        await pub.start()
        stop = asyncio.Event()
        self.stops["relay"] = stop

        async def run() -> None:
            try:
                await run_relay(
                    self.sessions, pub, stop, batch_size=5, poll_interval=0.02, topic=self.t.events
                )
            finally:
                await pub.stop()

        self.tasks["relay"] = asyncio.create_task(run())

    async def start_dispatcher(self, max_attempts: int = 7) -> None:
        producer = KafkaProducer(BOOTSTRAP)  # type: ignore[arg-type]
        await producer.start()
        http = httpx.AsyncClient(transport=httpx.MockTransport(self.merchant))
        d = Deliverer(
            self.sessions,
            http,
            producer,
            self.key,
            delays=FAST_DELAYS,
            max_attempts=max_attempts,
            retry_topic=self.t.retry,
            dlq_topic=self.t.dlq,
            rng=random.Random(3),  # noqa: S311
            check_url=approve_any_url,
        )
        stop = asyncio.Event()
        self.stops["dispatcher"] = stop

        async def run() -> None:
            try:
                await asyncio.gather(
                    run_main_consumer(d, BOOTSTRAP, self.t.group, stop, topic=self.t.events),  # type: ignore[arg-type]
                    run_retry_consumer(d, BOOTSTRAP, self.t.group, stop, topic=self.t.retry),  # type: ignore[arg-type]
                )
            finally:
                await producer.stop()
                await http.aclose()

        self.tasks["dispatcher"] = asyncio.create_task(run())

    async def kill(self, name: str) -> None:
        """No graceful stop: like SIGKILL, in-flight work is cancelled where it stands."""
        self.tasks[name].cancel()
        await asyncio.gather(self.tasks[name], return_exceptions=True)

    async def stop_all(self) -> None:
        for name in self.tasks:
            self.stops[name].set()
        await asyncio.wait(list(self.tasks.values()), timeout=20)
        for task in self.tasks.values():
            task.cancel()
        await asyncio.gather(*self.tasks.values(), return_exceptions=True)


async def _seed(engine: AsyncEngine, key: str, payments: int) -> dict[str, list[str]]:
    mid = await make_webhook_merchant(engine, key, secret=SECRET)
    expected = {}
    for _ in range(payments):
        pid = new_id("payment")
        expected[pid] = await insert_outbox(engine, pid, mid, LIFECYCLE)
    return expected


async def _until(predicate, seconds: float = 40.0) -> None:  # type: ignore[no-untyped-def]
    deadline = asyncio.get_running_loop().time() + seconds
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.05)


def _event_id(doc: dict[str, Any]) -> str:
    """Events carry event_id at the top; dead-letter messages wrap the event."""
    return str(doc["event_id"] if "event_id" in doc else doc["event"]["event_id"])


async def _topic_event_ids(topic: str) -> list[str]:
    c = AIOKafkaConsumer(
        topic, bootstrap_servers=BOOTSTRAP, auto_offset_reset="earliest", enable_auto_commit=False
    )
    await c.start()
    out: list[str] = []
    try:
        while True:
            batch = await c.getmany(timeout_ms=1500)
            if not batch:
                return out
            out += [_event_id(json.loads(r.value)) for recs in batch.values() for r in recs]
    finally:
        await c.stop()


async def test_every_event_reaches_the_merchant_once_in_order(engine, topics_) -> None:  # type: ignore[no-untyped-def]
    key = Fernet.generate_key().decode()
    merchant = Merchant()
    expected = await _seed(engine, key, 30)
    stack = Stack(engine, topics_, merchant, key)
    await stack.start_relay()
    await stack.start_dispatcher()
    try:
        await _until(lambda: len(merchant.received) >= 30 * len(LIFECYCLE))
    finally:
        await stack.stop_all()
    assert len(merchant.received) == 30 * len(LIFECYCLE)  # no duplicates without failures
    assert merchant.effective() == expected  # complete and in order per payment
    assert merchant.bad_signatures == 0


async def test_merchant_outage_then_recovery_delivers_everything(engine, topics_) -> None:  # type: ignore[no-untyped-def]
    key = Fernet.generate_key().decode()
    merchant = Merchant(down=True)
    expected = await _seed(engine, key, 10)
    stack = Stack(engine, topics_, merchant, key)
    await stack.start_relay()
    await stack.start_dispatcher()
    try:

        async def failed_attempts() -> int:
            async with engine.connect() as c:
                return int(
                    (
                        await c.execute(
                            text(
                                "SELECT count(*) FROM webhooks.webhook_deliveries WHERE status='failed'"
                            )
                        )
                    ).scalar_one()
                )

        deadline = asyncio.get_running_loop().time() + 40
        while (
            await failed_attempts() < 20
        ):  # first attempts and some retries all hit the dead merchant
            assert asyncio.get_running_loop().time() < deadline, "no attempts reached the merchant"
            await asyncio.sleep(0.1)
        assert merchant.received == []
        merchant.down = False
        await _until(
            lambda: (
                {e for ids in merchant.effective().values() for e in ids}
                == {e for ids in expected.values() for e in ids}
            )
        )
    finally:
        await stack.stop_all()
    async with engine.connect() as c:
        failed = (
            await c.execute(
                text("SELECT count(*) FROM webhooks.webhook_deliveries WHERE status='failed'")
            )
        ).scalar_one()
    assert failed >= 10  # the outage really produced failed attempts in the delivery log


async def test_seven_failed_attempts_end_in_the_dlq(engine, topics_) -> None:  # type: ignore[no-untyped-def]
    key = Fernet.generate_key().decode()
    merchant = Merchant(down=True)
    expected = await _seed(engine, key, 1)
    event_ids = next(iter(expected.values()))
    stack = Stack(engine, topics_, merchant, key)
    await stack.start_relay()
    await stack.start_dispatcher()
    try:

        async def dead() -> int:
            async with engine.connect() as c:
                return int(
                    (
                        await c.execute(
                            text(
                                "SELECT count(*) FROM webhooks.webhook_deliveries WHERE status='dead_lettered'"
                            )
                        )
                    ).scalar_one()
                )

        deadline = asyncio.get_running_loop().time() + 40
        while await dead() < len(event_ids):
            assert asyncio.get_running_loop().time() < deadline, (
                "events never reached dead_lettered"
            )
            await asyncio.sleep(0.1)
    finally:
        await stack.stop_all()
    assert set(await _topic_event_ids(topics_.dlq)) == set(event_ids)
    async with engine.connect() as c:
        attempts = (
            await c.execute(text("SELECT max(attempt) FROM webhooks.webhook_deliveries"))
        ).scalar_one()
    assert attempts == 7


async def test_killing_the_relay_mid_run_loses_no_event(engine, topics_) -> None:  # type: ignore[no-untyped-def]
    key = Fernet.generate_key().decode()
    expected = await _seed(engine, key, 40)
    wanted = {e for ids in expected.values() for e in ids}
    stack = Stack(engine, topics_, Merchant(), key)
    await stack.start_relay()
    deadline = asyncio.get_running_loop().time() + 30
    while True:  # kill it once it has published something but before it has finished
        async with engine.connect() as c:
            done = (
                await c.execute(
                    text("SELECT count(*) FROM payments.outbox WHERE published_at IS NOT NULL")
                )
            ).scalar_one()
        if done >= 5:
            break
        assert asyncio.get_running_loop().time() < deadline, "relay never started publishing"
        await asyncio.sleep(0.01)
    await stack.kill("relay")
    await stack.start_relay()
    try:

        async def unpublished() -> int:
            async with engine.connect() as c:
                return int(
                    (
                        await c.execute(
                            text("SELECT count(*) FROM payments.outbox WHERE published_at IS NULL")
                        )
                    ).scalar_one()
                )

        deadline = asyncio.get_running_loop().time() + 40
        while await unpublished():
            assert asyncio.get_running_loop().time() < deadline, "relay did not finish"
            await asyncio.sleep(0.05)
    finally:
        await stack.stop_all()
    on_topic = await _topic_event_ids(topics_.events)
    assert (
        set(on_topic) == wanted
    )  # nothing lost; duplicates (len(on_topic) > len(wanted)) are allowed


async def test_killing_the_dispatcher_mid_run_loses_no_event(engine, topics_) -> None:  # type: ignore[no-untyped-def]
    key = Fernet.generate_key().decode()
    merchant = Merchant(fail_rate=0.3)
    expected = await _seed(engine, key, 30)
    wanted = {e for ids in expected.values() for e in ids}
    stack = Stack(engine, topics_, merchant, key)
    await stack.start_relay()
    await stack.start_dispatcher()
    await _until(lambda: len(merchant.received) >= 5)  # it is joined and delivering
    await stack.kill("dispatcher")
    await stack.start_dispatcher()
    try:
        await _until(
            lambda: {e for ids in merchant.effective().values() for e in ids} == wanted, seconds=60
        )
    finally:
        await stack.stop_all()
