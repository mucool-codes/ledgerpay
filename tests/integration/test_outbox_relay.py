"""Outbox relay against a real PostgreSQL. Kafka is replaced by an in-memory publisher here;
the real-Kafka version is in test_events_kafka.py."""

from __future__ import annotations

import asyncio
import json
import random

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from libs.common.config import get_settings
from libs.common.ids import new_id
from services.outbox_relay.relay import relay_once, run_relay
from tests.integration.events_support import LIFECYCLE, insert_outbox, make_webhook_merchant

pytestmark = pytest.mark.integration


class MemoryPublisher:
    """Records what 'Kafka' received. A random await between messages gives two relays a real
    chance to interleave, which is what exposes ordering bugs."""

    def __init__(self, fail_after: int | None = None) -> None:
        self.log: list[tuple[str, str]] = []  # (payment_id, event_id) in publish order
        self.fail_after = fail_after

    async def publish_batch(self, topic: str, messages: list[tuple[bytes, bytes]]) -> None:
        for key, value in messages:
            await asyncio.sleep(random.random() * 0.002)  # noqa: S311
            if self.fail_after is not None and len(self.log) >= self.fail_after:
                raise RuntimeError("broker went away")
            self.log.append((key.decode(), json.loads(value)["event_id"]))


@pytest.fixture
async def sessions(engine: AsyncEngine) -> async_sessionmaker:  # type: ignore[type-arg]
    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM payments.outbox"))
    return async_sessionmaker(engine, expire_on_commit=False)


async def _seed(engine: AsyncEngine, payments: int) -> dict[str, list[str]]:
    mid = await make_webhook_merchant(engine, get_settings().secrets_key or _key())
    expected = {}
    for _ in range(payments):
        pid = new_id("payment")
        expected[pid] = await insert_outbox(engine, pid, mid, LIFECYCLE)
    return expected


def _key() -> str:
    from cryptography.fernet import Fernet

    return Fernet.generate_key().decode()


async def test_single_relay_publishes_everything_in_order(engine, sessions) -> None:  # type: ignore[no-untyped-def]
    expected = await _seed(engine, 5)
    pub = MemoryPublisher()
    stop = asyncio.Event()
    task = asyncio.create_task(run_relay(sessions, pub, stop, batch_size=7, poll_interval=0.01))
    await _wait_until_published(engine, 15)
    stop.set()
    await task
    for pid, ids in expected.items():
        assert [e for p, e in pub.log if p == pid] == ids


async def test_two_relays_keep_per_payment_order(engine, sessions) -> None:  # type: ignore[no-untyped-def]
    """Two relays, small batches, SKIP LOCKED: each payment's events must still be published
    in the order they were written, and none may be lost."""
    expected = await _seed(engine, 40)
    pub = MemoryPublisher()
    stop = asyncio.Event()
    tasks = [
        asyncio.create_task(run_relay(sessions, pub, stop, batch_size=10, poll_interval=0.005))
        for _ in range(2)
    ]
    await _wait_until_published(engine, 40 * len(LIFECYCLE))
    stop.set()
    await asyncio.gather(*tasks)
    for pid, ids in expected.items():
        assert [e for p, e in pub.log if p == pid] == ids
    assert len(pub.log) == 40 * len(LIFECYCLE)  # no duplicates when nothing crashed


async def test_failure_before_commit_publishes_again_and_loses_nothing(engine, sessions) -> None:  # type: ignore[no-untyped-def]
    expected = await _seed(engine, 3)
    flaky = MemoryPublisher(fail_after=2)
    with pytest.raises(RuntimeError):
        await relay_once(sessions, flaky, batch_size=100)
    async with engine.connect() as conn:
        left = (
            await conn.execute(
                text("SELECT count(*) FROM payments.outbox WHERE published_at IS NULL")
            )
        ).scalar_one()
    assert left == 3 * len(LIFECYCLE)  # nothing was marked, because the commit never happened
    healthy = MemoryPublisher()
    while await relay_once(sessions, healthy, batch_size=100):
        pass
    seen = {e for _, e in flaky.log} | {e for _, e in healthy.log}
    assert seen == {e for ids in expected.values() for e in ids}
    for pid, ids in expected.items():  # the clean pass is complete and ordered
        assert [e for p, e in healthy.log if p == pid] == ids


async def test_unknown_event_type_is_passed_through(engine, sessions) -> None:  # type: ignore[no-untyped-def]
    pid = new_id("payment")
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO payments.outbox (id, aggregate_id, event_type, payload)"
                " VALUES (:id, :a, 'webhook.resend', CAST(:p AS jsonb))"
            ),
            {
                "id": new_id("event"),
                "a": pid,
                "p": json.dumps(
                    {"event_id": new_id("event"), "requested_at": "2026-12-25T00:00:00+00:00"}
                ),
            },
        )
    pub = MemoryPublisher()
    assert await relay_once(sessions, pub) == 1


async def test_invalid_row_is_left_unpublished_and_others_proceed(engine, sessions) -> None:  # type: ignore[no-untyped-def]
    bad = new_id("event")
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO payments.outbox (id, aggregate_id, event_type, payload)"
                " VALUES (:id, :a, 'payment.created', '{\"amount\": 1.5}'::jsonb)"
            ),
            {"id": bad, "a": new_id("payment")},
        )
    expected = await _seed(engine, 1)
    pub = MemoryPublisher()
    total = 0
    while n := await relay_once(sessions, pub):  # one event per payment per batch
        total += n
    assert total == len(LIFECYCLE)
    async with engine.connect() as conn:
        row = (
            await conn.execute(
                text("SELECT published_at FROM payments.outbox WHERE id = :i"), {"i": bad}
            )
        ).scalar_one()
    assert row is None
    assert len(expected) == 1


async def _wait_until_published(engine: AsyncEngine, count: int, patience: float = 30) -> None:
    async def done() -> bool:
        async with engine.connect() as conn:
            n = (
                await conn.execute(
                    text("SELECT count(*) FROM payments.outbox WHERE published_at IS NOT NULL")
                )
            ).scalar_one()
        return int(n) >= count

    deadline = asyncio.get_running_loop().time() + patience
    while not await done():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("relay did not publish everything in time")
        await asyncio.sleep(0.05)


async def test_relay_keeps_the_trace_id_of_the_row_in_the_message(engine, sessions) -> None:  # type: ignore[no-untyped-def]
    tp = "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"
    expected = await _seed(engine, 1)
    (pid,) = expected
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE payments.outbox SET traceparent = :tp WHERE aggregate_id = :p"),
            {"tp": tp, "p": pid},
        )

    class Capture:
        def __init__(self) -> None:
            self.docs: list[dict[str, object]] = []

        async def publish_batch(self, topic: str, messages: list[tuple[bytes, bytes]]) -> None:
            self.docs += [json.loads(v) for _, v in messages]

    cap = Capture()
    while await relay_once(sessions, cap, batch_size=100):
        pass
    # Same trace id. The span id changes when tracing is on, because the relay adds its own span.
    trace_id = tp.split("-")[1]
    assert cap.docs and all(str(d["traceparent"]).split("-")[1] == trace_id for d in cap.docs)
