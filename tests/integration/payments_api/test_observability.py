"""One trace from the API to the webhook, and the sampled gauges, against real services.

The first test needs PostgreSQL and Kafka and runs the real API, relay and dispatcher code. Only
the bank and the merchant's server are faked."""

from __future__ import annotations

import asyncio
import json
import math
import os
import uuid

import httpx
import pytest
from aiokafka.admin import AIOKafkaAdminClient, NewTopic
from opentelemetry import trace
from opentelemetry.sdk.trace import ReadableSpan
from prometheus_client import REGISTRY
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from libs.common.telemetry import samplers
from libs.common.telemetry.db import trace_engine
from libs.common.telemetry.http import TracedClient
from services.outbox_relay.kafka import KafkaPublisher
from services.outbox_relay.relay import relay_once, run_relay
from services.payments_api.container import Container
from services.webhook_dispatcher.deliver import Deliverer
from services.webhook_dispatcher.runner import KafkaProducer, run_main_consumer, run_retry_consumer
from tests.integration.events_support import approve_any_url
from tests.integration.payments_api.conftest import new_merchant
from tests.telemetry_support import fresh_spans

BOOTSTRAP = os.environ.get("TEST_KAFKA_BOOTSTRAP", "")
pytestmark = pytest.mark.integration
needs_kafka = pytest.mark.skipif(not BOOTSTRAP, reason="set TEST_KAFKA_BOOTSTRAP")


def _gauge(name: str, **labels: str) -> float:
    value = REGISTRY.get_sample_value(name, labels)
    assert value is not None, name
    return value


def _tid(span: ReadableSpan) -> int:
    assert span.context is not None
    return int(span.context.trace_id)


class _Discard:
    async def publish_batch(self, topic: str, messages: list[tuple[bytes, bytes]]) -> None:
        pass


async def _drain(engine: AsyncEngine) -> None:
    while await relay_once(async_sessionmaker(engine), _Discard()):
        pass


async def _topics(*names: str) -> None:
    admin = AIOKafkaAdminClient(bootstrap_servers=BOOTSTRAP)
    await admin.start()
    await admin.create_topics([NewTopic(n, 2, 1) for n in names])
    await admin.close()


@needs_kafka
async def test_one_trace_runs_from_the_api_through_kafka_to_the_webhook_and_its_retry(
    client: httpx.AsyncClient, api_engine: AsyncEngine, container: Container, migrated_url: str
) -> None:
    await _drain(api_engine)  # rows left by other tests
    suffix = uuid.uuid4().hex[:8]
    events, retry, dlq = f"ev-{suffix}", f"rt-{suffix}", f"dq-{suffix}"
    await _topics(events, retry, dlq)
    merchant = await new_merchant(client, webhook_url="http://merchant.test/hook")

    received: list[str] = []
    all_received = asyncio.Event()

    def receiver(request: httpx.Request) -> httpx.Response:
        doc = json.loads(request.content)
        received.append(doc["event_type"])
        if len(received) == 3:  # created, authorized (503), authorized again
            all_received.set()
        first_try = request.headers["Ledgerpay-Attempt"] == "1"
        fails = doc["event_type"] == "payment.authorized" and first_try
        return httpx.Response(503 if fails else 200)

    engine = create_async_engine(migrated_url)
    trace_engine(engine)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    publisher, producer = KafkaPublisher(BOOTSTRAP), KafkaProducer(BOOTSTRAP)
    await publisher.start()
    await producer.start()
    stop = asyncio.Event()
    http = TracedClient(peer="merchant", transport=httpx.MockTransport(receiver))
    d = Deliverer(
        sessions,
        http,
        producer,
        container.settings.secrets_key,
        delays=(0.2,),
        max_attempts=2,
        retry_topic=retry,
        dlq_topic=dlq,
        check_url=approve_any_url,
    )
    spans = fresh_spans()
    group = f"g-{suffix}"
    tasks = [
        asyncio.create_task(run_relay(sessions, publisher, stop, poll_interval=0.02, topic=events)),
        asyncio.create_task(run_main_consumer(d, BOOTSTRAP, group, stop, topic=events)),
        asyncio.create_task(run_retry_consumer(d, BOOTSTRAP, group, stop, topic=retry)),
    ]
    try:
        pid = await merchant.authorized_payment()
        await asyncio.wait_for(all_received.wait(), 40)
    finally:
        stop.set()
        await asyncio.gather(*tasks)
        await publisher.stop()
        await producer.stop()
        await http.aclose()
        await engine.dispose()

    done = spans.get_finished_spans()
    (root,) = [s for s in done if s.name == "POST /v1/payments"]
    mine = [s for s in done if _tid(s) == _tid(root)]
    names = [s.name for s in mine]
    assert names.count("outbox publish") == 2
    assert names.count("webhook deliver") == 2
    assert names.count("webhook retry") == 1
    assert names.count("merchant POST") == 3
    assert "db INSERT" in names  # the dispatcher recording its attempt
    # It is a tree, not just a shared id: each webhook hangs below the relay's publish span,
    # and those hang below the API request.
    by_id = {s.context.span_id: s for s in mine if s.context}
    for s in mine:
        if s.name in ("webhook deliver", "webhook retry"):
            assert s.parent and by_id[s.parent.span_id].name == "outbox publish"
        if s.name == "outbox publish":
            assert s.parent and root.context and s.parent.span_id == root.context.span_id
            assert s.attributes and s.attributes["payment_id"] == pid
    # The stored string is the same trace, so a person can go from a row to its trace.
    async with api_engine.connect() as c:
        stored = (
            await c.execute(
                text("SELECT DISTINCT traceparent FROM payments.outbox WHERE aggregate_id = :p"),
                {"p": pid},
            )
        ).scalars()
        assert all(trace.format_trace_id(_tid(root)) in str(tp) for tp in stored)


@needs_kafka
async def test_consumer_lag_counts_unread_messages_and_recovers_after_an_error() -> None:
    from aiokafka import AIOKafkaConsumer, TopicPartition
    from aiokafka.structs import OffsetAndMetadata

    topic, group = f"lag-{uuid.uuid4().hex[:8]}", f"lg-{uuid.uuid4().hex[:8]}"
    await _topics(topic)
    pub = KafkaPublisher(BOOTSTRAP)
    await pub.start()
    await pub.publish_batch(topic, [(str(i).encode(), b"{}") for i in range(10)])
    await pub.stop()
    sampler = samplers.ConsumerLagSampler(BOOTSTRAP, [(group, topic)])

    def lag() -> float:
        return _gauge("ledgerpay_kafka_consumer_lag", group=group, topic=topic)

    try:
        await sampler.sample()
        assert lag() == 10  # the group has never committed: everything is unread
        consumer = AIOKafkaConsumer(
            bootstrap_servers=BOOTSTRAP, group_id=group, enable_auto_commit=False
        )
        tps = [TopicPartition(topic, p) for p in (0, 1)]
        consumer.assign(tps)
        await consumer.start()
        ends = await consumer.end_offsets(tps)
        busiest = max(tps, key=lambda tp: ends[tp])
        await consumer.commit({busiest: OffsetAndMetadata(ends[busiest], "")})
        await consumer.stop()
        await sampler.sample()
        assert lag() == 10 - ends[busiest]
    finally:
        await sampler.close()
    broken = samplers.ConsumerLagSampler("localhost:1", [(group, topic)])
    with pytest.raises(Exception):  # noqa: B017
        await broken.sample()
    assert math.isnan(lag())  # not the last good number


async def test_outbox_lag_and_payment_counts_are_read_from_the_database(
    client: httpx.AsyncClient, api_engine: AsyncEngine
) -> None:
    sessions = async_sessionmaker(api_engine)
    await _drain(api_engine)
    await samplers.sample_outbox_lag(sessions)
    assert _gauge("ledgerpay_outbox_lag_seconds") == 0
    await samplers.sample_payments(sessions)
    before = _gauge("ledgerpay_payments", status="captured")

    merchant = await new_merchant(client)
    pid = await merchant.captured_payment()
    async with api_engine.begin() as c:
        await c.execute(
            text(
                "UPDATE payments.outbox SET created_at = now() - interval '90 seconds'"
                " WHERE aggregate_id = :p"
            ),
            {"p": pid},
        )
    await samplers.sample_outbox_lag(sessions)
    assert 90 <= _gauge("ledgerpay_outbox_lag_seconds") < 120
    await samplers.sample_payments(sessions)
    assert _gauge("ledgerpay_payments", status="captured") == before + 1

    dead = create_async_engine("postgresql+asyncpg://x:x@localhost:1/x")
    with pytest.raises(OSError):
        await samplers.sample_outbox_lag(async_sessionmaker(dead))
    assert math.isnan(_gauge("ledgerpay_outbox_lag_seconds"))
    await _drain(api_engine)


async def test_metrics_endpoint_is_open_and_uses_route_templates(
    client: httpx.AsyncClient,
) -> None:
    merchant = await new_merchant(client)
    pid = await merchant.authorized_payment()
    r = await client.get("/metrics")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/plain")
    assert 'route="/v1/payments",status="201"' in r.text
    assert pid not in r.text and merchant.id not in r.text
