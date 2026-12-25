"""Rows written by the real payments API, carried by the real relay and dispatcher code to a
fake merchant. Kafka is replaced by a list (the Kafka path is in test_events_kafka.py)."""

from __future__ import annotations

import json
import time

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from libs.events import topics
from services.outbox_relay.relay import relay_once
from services.payments_api.container import Container
from services.webhook_dispatcher.deliver import Deliverer
from services.webhook_dispatcher.messages import RetryMessage
from services.webhook_dispatcher.signing import SIGNATURE_HEADER, verify
from tests.integration.events_support import approve_any_url
from tests.integration.payments_api.conftest import new_merchant

pytestmark = pytest.mark.integration


class ListKafka:
    """Plays Kafka for the relay (publish_batch) and for the dispatcher (send)."""

    def __init__(self) -> None:
        self.events: list[bytes] = []
        self.sent: list[tuple[str, bytes]] = []

    async def publish_batch(self, topic: str, messages: list[tuple[bytes, bytes]]) -> None:
        self.events += [v for _, v in messages]

    async def send(self, topic: str, key: bytes, value: bytes) -> None:
        self.sent.append((topic, value))


class Receiver:
    def __init__(self, secret: str) -> None:
        self.secret, self.down = secret, False
        self.bodies: list[dict[str, object]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert verify(
            self.secret, request.content, request.headers[SIGNATURE_HEADER], int(time.time())
        )
        if self.down:
            return httpx.Response(500)
        self.bodies.append(json.loads(request.content))
        return httpx.Response(200)


async def _drain_relay(engine: AsyncEngine, kafka: ListKafka) -> None:
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    while await relay_once(sessions, kafka):
        pass


async def test_api_events_reach_the_merchant_in_order_and_resend_works(
    client: httpx.AsyncClient, api_engine: AsyncEngine, container: Container
) -> None:
    async with api_engine.begin() as c:
        await c.execute(text("DELETE FROM webhooks.webhook_deliveries"))
    merchant = await new_merchant(client, webhook_url="http://merchant.test/hook")
    receiver = Receiver(merchant.webhook_secret)
    kafka = ListKafka()
    http = httpx.AsyncClient(transport=httpx.MockTransport(receiver))
    sessions = async_sessionmaker(api_engine, expire_on_commit=False)
    d = Deliverer(
        sessions,
        http,
        kafka,
        container.settings.secrets_key,
        max_attempts=2,
        check_url=approve_any_url,
    )

    pid = await merchant.captured_payment(50_000)
    assert (await merchant.refund(pid, 10_000)).status_code in (200, 201)
    await _drain_relay(api_engine, kafka)
    for raw in kafka.events:
        await d.handle_payment_event(raw)

    got = [(b["event_type"], b["data"]["payment_id"]) for b in receiver.bodies]  # type: ignore[index]
    mine = [e for e in kafka.events if json.loads(e)["data"].get("payment_id") == pid]
    assert [json.loads(e)["event_type"] for e in mine] == [t for t, p in got if p == pid]
    assert [t for t, p in got if p == pid][:3] == [
        "payment.created", "payment.authorized", "payment.captured",
    ]  # fmt: skip

    # Merchant goes down: next payment's events exhaust 2 attempts and are dead-lettered.
    receiver.down = True
    kafka.events.clear()
    kafka.sent.clear()
    pid2 = await merchant.authorized_payment(20_000)
    await _drain_relay(api_engine, kafka)
    for raw in kafka.events:
        await d.handle_payment_event(raw)
    while kafka.sent and kafka.sent[-1][0] == topics.WEBHOOKS_RETRY:
        await d.handle_retry(RetryMessage.model_validate_json(kafka.sent.pop()[1]))
    dead = await api_engine.connect()
    try:
        row = (
            await dead.execute(
                text(
                    "SELECT d.id, d.event_id FROM webhooks.webhook_deliveries d"
                    " JOIN payments.outbox o ON o.id = d.event_id"
                    " WHERE d.status = 'dead_lettered' AND o.aggregate_id = :p LIMIT 1"
                ),
                {"p": pid2},
            )
        ).first()
    finally:
        await dead.close()
    assert row is not None, "nothing was dead-lettered"

    # Merchant recovers; re-send through the real API endpoint, then relay and dispatcher.
    receiver.down = False
    receiver.bodies.clear()
    kafka.events.clear()
    r = await client.post(
        f"/v1/webhook_deliveries/{row.id}/retry",
        headers={"Authorization": f"Bearer {merchant.api_key}", "Idempotency-Key": "resend-1"},
    )
    assert r.status_code == 202, r.text
    await _drain_relay(api_engine, kafka)
    for raw in kafka.events:
        await d.handle_payment_event(raw)
    assert [b["event_id"] for b in receiver.bodies] == [row.event_id]
